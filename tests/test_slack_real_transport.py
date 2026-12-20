"""Real Slack transport and `slack serve` against stub WebClient / Socket Mode clients (no network).
The payload shapes below follow Slack's documented events_api / block_actions envelopes; the exact
live fields are unverified until the real test (ADR-0011). Skipped without `slack_sdk`; the
missing-SDK CLI test lives in test_slack_bridge.py."""

import collections
import json
import logging
import signal
import subprocess
import time
from urllib.error import URLError

import pytest

pytest.importorskip("slack_sdk")
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from maestro import MaestroError, questions, slack_bridge, store
from maestro.slack_bridge import Disconnected, SlackTransport, Unknown, serve, to_event

from test_questions import HUMAN, ask, budget_exhausted_run, classify_as, count, resumed_events
from test_slack_bridge import IDENT, bridge

BOT = "xoxb-" + "1111111111-2222222222-FAKEFAKEFAKEFAKE"
APP = "xapp-" + "1-A0FAKE-3333333333-fakefakefakefake"


class Resp(dict):
    status_code = 200
    headers: dict = {}


def api_error(error, status=200, headers=None, **extra):
    r = Resp(ok=False, error=error, **extra)
    r.status_code, r.headers = status, headers or {}
    return SlackApiError("The request to the Slack API failed.", r)


class FakeWeb:
    """chat.postMessage / conversations.history|replies (cursor pages of `page`, `oldest`) / conversations.info."""

    def __init__(self, page=200):
        self.calls, self.posted, self.fail, self.page = [], [], None, page
        self.dm = {"id": "D0", "is_im": True, "user": "U0"}

    def chat_postMessage(self, **kw):
        self.calls.append(("chat_postMessage", kw))
        if self.fail:
            raise self.fail
        ts = f"{int(time.time())}.{len(self.posted):06d}"
        self.posted.append({**kw, "ts": ts})
        return Resp(ok=True, ts=ts)

    def conversations_info(self, **kw):
        self.calls.append(("conversations_info", kw))
        return Resp(ok=True, channel=self.dm)

    def _search(self, name, kw, msgs):
        self.calls.append((name, kw))
        if self.fail:
            raise self.fail
        msgs = [m for m in msgs if float(m["ts"]) >= float(kw.get("oldest") or 0)]
        start = int(kw.get("cursor") or 0)
        more = start + self.page < len(msgs)
        return Resp(ok=True, messages=[{"ts": m["ts"], **({"metadata": m["metadata"]} if kw.get(
            "include_all_metadata") else {})} for m in msgs[start:start + self.page]],
                    response_metadata={"next_cursor": str(start + self.page) if more else ""})

    def per_key(self):
        """chat.postMessage calls per maestro item key (each key must be posted once)."""
        return collections.Counter(kw["metadata"]["event_payload"]["item_key"]
                                   for name, kw in self.calls if name == "chat_postMessage")

    def conversations_history(self, **kw):
        return self._search("conversations_history", kw, [m for m in self.posted if not m.get("thread_ts")][::-1])

    def conversations_replies(self, **kw):
        return self._search("conversations_replies", kw, [m for m in self.posted if m.get("thread_ts") == kw["ts"]])


class FakeSocket:
    """Delivers `envelopes` from a 'worker thread' on connect; records ACKs and what was persisted then."""

    def __init__(self, conn, envelopes=(), session="S1"):
        self.conn, self.envelopes, self.session = conn, list(envelopes), session
        self.socket_mode_request_listeners, self.acks, self.closed = [], [], False

    def connect(self):
        for env in self.envelopes:
            req = SocketModeRequest.from_dict(env)
            for listener in self.socket_mode_request_listeners:
                listener(self, req)

    def session_id(self):
        return self.session

    def is_connected(self):
        return True

    def send_socket_mode_response(self, resp):
        inbox = [r[0] for r in self.conn.execute("SELECT payload FROM slack_inbox")]
        self.acks.append((resp.envelope_id, inbox))

    def close(self):
        self.closed = True


def run_serve(repo, conn, web, sock, **kw):
    lines = []
    kw.setdefault("pilot", False)  # the autopilot (it starts drives) is tested in test_acceptance_hitl.py
    assert serve(repo.root, conn, web, sock, SocketModeResponse, once=True, emit=lambda **kv: lines.append(kv),
                 **kw) == 0
    assert sock.closed
    return lines


def dm_envelope(eid, text, thread_ts=None, user="U0", **event):
    return {"type": "events_api", "envelope_id": f"env-{eid}", "accepts_response_payload": False,
            "payload": {"token": "verification-token", "team_id": "T0", "api_app_id": "A0",
                        "type": "event_callback", "event_id": eid, "event_time": 1,
                        "authorizations": [{"team_id": "T0", "user_id": "UBOT", "is_bot": True}],
                        "event": {"type": "message", "channel": "D0", "channel_type": "im", "user": user,
                                  "text": text, "ts": f"{eid[-1]}.000200", "event_ts": "1.0", "team": "T0",
                                  "blocks": [], "client_msg_id": "c1",
                                  **({"thread_ts": thread_ts} if thread_ts else {}), **event}}}


def click_envelope(posted, element, action_ts="1700000099.000300"):
    """A block_actions payload as Slack documents it: the clicked message is the bot's own (bot_id)."""
    return {"type": "interactive", "envelope_id": "env-click", "accepts_response_payload": False,
            "payload": {"type": "block_actions", "token": "verification-token",
                        "user": {"id": "U0", "username": "approver", "name": "approver", "team_id": "T0"},
                        "api_app_id": "A0", "trigger_id": "t", "response_url": "https://hooks.slack.invalid/x",
                        "team": {"id": "T0", "domain": "example"},
                        "container": {"type": "message", "message_ts": posted["ts"], "channel_id": "D0",
                                      "is_ephemeral": False},
                        "channel": {"id": "D0", "name": "directmessage"},
                        "message": {"type": "message", "bot_id": "B0", "user": "UBOT", "ts": posted["ts"],
                                    "text": posted["text"], "blocks": posted["blocks"]},
                        "state": {"values": {}},
                        "actions": [{"type": "button", "block_id": "maestro_choices", **element,
                                     "action_ts": action_ts}]}}


@pytest.fixture
def asked_real(repo):
    """A budget question posted through serve -> SlackTransport -> FakeWeb."""
    run_id, conn = budget_exhausted_run(repo)
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="one more review round", text="lead log", checkpoint=True)["question_id"]
    web = FakeWeb()
    run_serve(repo, b.conn, web, FakeSocket(b.conn))
    return run_id, b.conn, qid, web


# --- post / find / errors ------------------------------------------------------------------------
def test_question_post_has_metadata_buttons_and_fallback_text(asked_real):
    run_id, conn, qid, web = asked_real
    q = questions._q(conn, run_id, qid)
    post = web.posted[0]
    key = slack_bridge.question_key(conn, run_id, qid) + f":ask:v{q['option_version']}"
    assert post["metadata"] == {"event_type": "maestro_item", "event_payload": {"item_key": key}}
    assert post["channel"] == "D0" and "thread_ts" not in post and post["text"].startswith(f"{qid} · ")
    section, actions = post["blocks"]
    assert section["text"] == {"type": "plain_text", "text": post["text"]}
    opts = json.loads(q["options"])
    assert [e["value"] for e in actions["elements"]] == [f"{run_id}|{qid}|{q['option_version']}|{o['id']}"
                                                         for o in opts]
    assert len({e["action_id"] for e in actions["elements"]}) == len(opts)
    assert q["slack_ts"] == post["ts"]


def test_find_reconciles_by_metadata_in_history_and_thread():
    web, t = FakeWeb(), None
    t = SlackTransport(web)
    parent = t.post("D0", "q", None, "k:ask:v1")
    reply = t.post("D0", "ack", parent, "k:ack")
    assert t.find("D0", "k:ask:v1") == parent and t.find("D0", "k:ack", parent) == reply
    assert t.find("D0", "k:ack") is None and t.find("D0", "nope") is None
    assert web.calls[2] == ("conversations_history", {"channel": "D0", "include_all_metadata": True, "limit": 200})
    assert web.calls[3][1]["ts"] == parent and web.calls[3][1]["include_all_metadata"] is True


@pytest.mark.parametrize("err, post_exc, find_exc", [
    (api_error("ratelimited", 429), Disconnected, Disconnected),
    (api_error("internal_error", 503), Unknown, Disconnected),
    (URLError(ConnectionRefusedError()), Disconnected, Disconnected),
    (URLError(TimeoutError()), Unknown, Disconnected),
    (TimeoutError(), Unknown, Disconnected),
    (ConnectionResetError(), Unknown, Disconnected),
])
def test_error_mapping(err, post_exc, find_exc):
    web = FakeWeb()
    web.fail = err
    t = SlackTransport(web)
    with pytest.raises(post_exc):
        t.post("D0", "x", None, "k")
    with pytest.raises(find_exc):
        t.find("D0", "k")


def test_other_api_errors_are_clear_and_never_carry_the_token():
    web = FakeWeb()
    web.fail = api_error("invalid_auth", 200, token=BOT)
    with pytest.raises(MaestroError) as e:
        SlackTransport(web).post("D0", "x", None, "k")
    assert e.value.code == "slack_api_error" and "invalid_auth" in str(e.value) and BOT not in str(e.value)
    assert BOT not in json.dumps(e.value.details)


def test_unknown_post_is_found_by_key_not_reposted(repo):
    run_id, conn = budget_exhausted_run(repo)
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    ask(repo, run_id, issue="x")
    web = FakeWeb()
    b.t = SlackTransport(web)
    b.sync()
    real = web.chat_postMessage

    def lost_response(**kw):  # delivered, but the response never came back
        real(**kw)
        raise TimeoutError()
    web.chat_postMessage = lost_response
    assert b.flush()["pending"] == 1
    web.chat_postMessage = real
    assert b.flush()["sent"] == 1 and len(web.posted) == 1 and list(web.per_key().values()) == [1]


# --- envelopes -> Bridge events --------------------------------------------------------------------
def test_dm_and_threaded_reply_envelopes_map_to_bridge_events():
    ev = to_event("events_api", dm_envelope("Ev1", "hi")["payload"])
    assert ev == {"type": "event_callback", "event_id": "Ev1", "team_id": "T0",
                  "event": {"type": "message", "channel": "D0", "channel_type": "im", "user": "U0", "text": "hi",
                            "ts": "1.000200"}}
    ev = to_event("events_api", dm_envelope("Ev2", "A", thread_ts="9.1")["payload"])
    assert ev["event"]["thread_ts"] == "9.1"
    edited = to_event("events_api", dm_envelope("Ev3", "A", subtype="message_changed", edited={"ts": "1"},
                                                bot_id="B9")["payload"])["event"]
    assert edited["subtype"] == "message_changed" and edited["edited"] and edited["bot_id"] == "B9"
    assert "verification-token" not in json.dumps(ev)


def test_unknown_envelopes_are_acked_and_ignored(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    envs = [{"type": "slash_commands", "envelope_id": "e1", "payload": {"command": "/x"}},
            {"type": "interactive", "envelope_id": "e2", "payload": {"type": "view_submission"}},
            {"type": "events_api", "envelope_id": "e3", "payload": {"type": "app_rate_limited"}}]
    sock = FakeSocket(b.conn, envs)
    run_serve(repo, b.conn, FakeWeb(), sock)
    assert [a[0] for a in sock.acks] == ["e1", "e2", "e3"] and count(b.conn, "SELECT COUNT(*) FROM slack_inbox") == 0


def test_reply_in_thread_applies_and_is_acked_after_persisting(asked_real, repo):
    run_id, conn, qid, web = asked_real
    parent = web.posted[0]["ts"]
    sock = FakeSocket(conn, [dm_envelope("Ev7", "이번 run만 한 번 더", thread_ts=parent)], session="S2")
    lines = run_serve(repo, conn, web, sock)
    (env_id, inbox_then), = sock.acks
    assert env_id == "env-Ev7" and json.loads(inbox_then[0])["event_id"] == "Ev7"   # persisted before the ACK
    assert questions._q(conn, run_id, qid)["state"] == "answered" and len(resumed_events(conn, run_id)) == 1
    assert any(l.get("outcomes") == ["applied"] for l in lines)
    assert [p["thread_ts"] for p in web.posted if p.get("thread_ts")][-1:] == [parent]  # ack; resumed comes from the drive
    assert not any(p["text"].startswith("작업 재개") for p in web.posted)


def test_button_click_from_a_real_payload_applies_once(asked_real, repo):
    run_id, conn, qid, web = asked_real
    posted = web.posted[0]
    element = {k: posted["blocks"][1]["elements"][0][k] for k in ("action_id", "value")}
    env = click_envelope(posted, element)
    ev = to_event("interactive", env["payload"])
    assert ev["message"] == {"ts": posted["ts"]} and ev["user"] == {"id": "U0"}   # the bot's message body is dropped
    sock = FakeSocket(conn, [env, {**env, "envelope_id": "env-click-2"}])          # Slack redelivery
    run_serve(repo, conn, web, sock)
    assert len(sock.acks) == 2 and sock.acks[0][1]
    assert questions._q(conn, run_id, qid)["state"] == "answered"
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 1 and len(resumed_events(conn, run_id)) == 1


def test_no_ack_when_persisting_fails(asked_real, repo, monkeypatch):
    run_id, conn, qid, web = asked_real
    sock = FakeSocket(conn, [dm_envelope("Ev8", "A", thread_ts=web.posted[0]["ts"])], session="S3")

    def boom(self, ev):
        raise RuntimeError("disk full")
    monkeypatch.setattr(slack_bridge.Bridge, "receive", boom)
    with pytest.raises(RuntimeError):
        serve(repo.root, conn, web, sock, SocketModeResponse, once=True, emit=lambda **kv: None)
    assert sock.acks == [] and sock.closed


def test_new_session_reasks_open_questions_once(asked_real, repo):
    run_id, conn, qid, web = asked_real
    lines = run_serve(repo, conn, web, FakeSocket(conn, session="S9"))   # restart or reconnect: a new session
    assert lines[0] == {"status": "connected", "session": "S9", "reasked": 1}
    assert web.posted[-1]["thread_ts"] == web.posted[0]["ts"] and "다시 답해 주세요" in web.posted[-1]["text"]
    n = len(web.posted)
    assert run_serve(repo, conn, web, FakeSocket(conn, session="S9"))[0]["reasked"] == 0   # once per session
    assert len(web.posted) == n and set(web.per_key().values()) == {1}


# --- tokens, redaction, missing SDK ---------------------------------------------------------------
def test_env_tokens_take_precedence_over_keychain(repo, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or pytest.fail("keychain read"))
    monkeypatch.setenv("MAESTRO_SLACK_BOT_TOKEN", BOT)
    monkeypatch.setenv("MAESTRO_SLACK_APP_TOKEN", APP)
    assert slack_bridge.tokens(repo.root) == (BOT, APP) and calls == []


def test_keychain_services_come_from_config(repo, monkeypatch):
    monkeypatch.delenv("MAESTRO_SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("MAESTRO_SLACK_APP_TOKEN", APP)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[slack]\nbot_token_keychain = "other-bot"\n')
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, BOT + "\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    assert slack_bridge.tokens(repo.root) == (BOT, APP)
    assert seen == [["security", "find-generic-password", "-a", "maestro", "-s", "other-bot", "-w"]]


def test_token_errors_never_show_the_value(repo, monkeypatch):
    monkeypatch.setenv("MAESTRO_SLACK_BOT_TOKEN", "xoxp-" + "9" * 20)       # a user token, not a bot token
    with pytest.raises(MaestroError) as e:
        slack_bridge.tokens(repo.root)
    assert e.value.code == "slack_token_invalid" and "9" * 20 not in str(e.value)
    monkeypatch.delenv("MAESTRO_SLACK_BOT_TOKEN")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 44, "", "not found"))
    with pytest.raises(MaestroError) as e:
        slack_bridge.tokens(repo.root)
    assert e.value.code == "slack_token_missing"


def test_tokens_are_redacted_in_output_and_logs(caplog):
    text = f"bot {BOT} app {APP} other xoxe-{'1' * 12}"
    assert BOT not in questions.redact(text) and APP not in questions.redact(text) and "xoxe-1" not in questions.redact(text)
    log = slack_bridge._logger()
    with caplog.at_level(logging.WARNING, logger="maestro.slack"):
        log.warning("connect failed for %s", APP)
    assert APP not in caplog.text and "[REDACTED]" in caplog.text


def test_status_lines_are_redacted(asked_real, repo, capsys):
    run_id, conn, qid, web = asked_real
    capsys.readouterr()
    serve(repo.root, conn, web, FakeSocket(conn, [dm_envelope("Ev9", f"보고 {BOT}")], session="S4"),
          SocketModeResponse, once=True)
    out = capsys.readouterr().out
    assert out and BOT not in out and all(json.loads(l) for l in out.splitlines())


# --- review fixes (ADR-0011 "Review fixes") --------------------------------------------------------
def real_bridge(repo, page=200):
    """An open human question, queued but not posted yet, on a SlackTransport over FakeWeb."""
    run_id, conn = budget_exhausted_run(repo)
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="one more review round", text="lead log", checkpoint=True)["question_id"]
    web = FakeWeb(page)
    b.t = SlackTransport(web)
    b.sync()
    return b, web, run_id, qid


def lose_response(web):
    """The next post reaches Slack but its response never comes back (timeout)."""
    real = web.chat_postMessage

    def lost(**kw):
        web.chat_postMessage = real
        real(**kw)
        raise TimeoutError()
    web.chat_postMessage = lost


def outbox(conn, key=None):
    rows = [dict(r) for r in conn.execute("SELECT * FROM slack_outbox ORDER BY created_at, rowid")]
    return rows if key is None else next(r for r in rows if r["item_key"] == key)


def test_r1_click_and_reply_on_a_post_with_a_lost_response_wait_for_reconciliation(repo):
    b, web, run_id, qid = real_bridge(repo)
    lose_response(web)
    b.flush()
    posted = web.posted[0]
    assert questions._q(b.conn, run_id, qid)["slack_ts"] is None     # Slack shows it, we don't know its ts
    element = {k: posted["blocks"][1]["elements"][0][k] for k in ("action_id", "value")}
    b.receive(to_event("interactive", click_envelope(posted, element)["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev1", "A", thread_ts=posted["ts"])["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev2", "A", thread_ts=posted["ts"], user="U9")["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev3", "what is the status here?", thread_ts=posted["ts"])["payload"]))
    assert [r["outcome"] for r in b.process()] == ["ignored"]          # a stranger is still ignored at once
    assert count(b.conn, "SELECT COUNT(*) FROM slack_inbox WHERE state='received'") == 3  # "status" waits too
    b.flush()                                                           # reconciled by key: now the ts is known
    assert questions._q(b.conn, run_id, qid)["slack_ts"] == posted["ts"]
    assert b.process()[0]["outcome"] == "applied"
    assert count(b.conn, "SELECT COUNT(*) FROM question_decisions") == 1 and len(resumed_events(b.conn, run_id)) == 1


def test_r2_the_inbox_never_stores_a_token_or_a_strangers_message(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    b.receive(to_event("events_api", dm_envelope("Ev1", f"my token {BOT}")["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev2", "stranger's plan", user="U9")["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev3", "public plan", channel="C9")["payload"]))
    b.receive(to_event("events_api", dm_envelope("Ev4", "bot plan", bot_id="B1")["payload"]))
    rows = [r[0] for r in b.conn.execute("SELECT payload FROM slack_inbox ORDER BY id")]
    assert BOT not in "".join(rows) and "[REDACTED]" in rows[0]
    assert not any(w in "".join(rows) for w in ("stranger", "public plan", "bot plan", "U9", "C9"))
    assert [r["outcome"] for r in b.process()] == ["list", "ignored", "ignored", "ignored"]
    b.receive(to_event("events_api", dm_envelope("Ev2", "redelivered", user="U9")["payload"]))
    assert count(b.conn, "SELECT COUNT(*) FROM slack_inbox") == 4                        # dedup key kept


def test_r3_reconciliation_follows_cursor_pages_and_a_capped_lookup_stays_unknown(repo, monkeypatch):
    b, web, run_id, qid = real_bridge(repo, page=1)
    key = outbox(b.conn)[0]["item_key"]
    lose_response(web)
    b.flush()
    for i in range(3):                                   # newer messages push it to a later page
        web.chat_postMessage(channel="D0", text="noise", metadata={"event_type": "maestro_item",
                                                                    "event_payload": {"item_key": f"noise:{i}"}})
    monkeypatch.setattr(slack_bridge, "FIND_MAX_PAGES", 2)
    b.flush()
    assert outbox(b.conn, key)["state"] == "unknown" and web.per_key()[key] == 1   # not proven absent: no repost
    monkeypatch.setattr(slack_bridge, "FIND_MAX_PAGES", 10)
    assert b.flush()["sent"] == 1 and web.per_key()[key] == 1
    history = [kw for name, kw in web.calls if name == "conversations_history"]
    assert history[-1]["cursor"] == "3" and float(history[-1]["oldest"]) <= float(web.posted[0]["ts"])


def test_r4_an_unknown_reply_is_reconciled_in_the_thread_it_was_sent_to(repo, monkeypatch):
    monkeypatch.setattr(slack_bridge, "UNKNOWN_GRACE_S", 0)
    b, web, run_id, qid = real_bridge(repo)
    b.flush()
    parent = web.posted[0]["ts"]
    b.recover("s1")
    lose_response(web)
    b.flush()
    reask = next(r for r in outbox(b.conn) if r["kind"] == "reask")
    assert reask["state"] == "unknown" and reask["thread_ts"] == parent and reask["channel"] == "D0"
    b.conn.execute("UPDATE questions SET slack_ts='1.000001' WHERE run_id=?", (run_id,))   # the question moved on
    b.flush()
    assert outbox(b.conn, reask["item_key"])["state"] == "sent" and web.per_key()[reask["item_key"]] == 1


def test_r5_an_empty_lookup_right_after_a_timeout_does_not_repost(repo):
    b, web, run_id, qid = real_bridge(repo)
    key = outbox(b.conn)[0]["item_key"]
    web.fail = TimeoutError()                            # the request may still be in flight
    b.flush()
    web.fail = None
    b.flush()
    assert outbox(b.conn, key)["state"] == "unknown" and web.per_key()[key] == 1
    b.conn.execute("UPDATE slack_outbox SET unknown_at=unknown_at-? WHERE item_key=?",
                   (slack_bridge.UNKNOWN_GRACE_S + 1, key))
    assert b.flush()["sent"] == 1 and web.per_key()[key] == 2


def test_r6_flush_acks_inbound_events_between_posts_and_stops_on_sigterm(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    with store.tx(b.conn):
        for k in ("k1", "k2"):
            slack_bridge.enqueue(b.conn, k, None, None, "status", k)
    web = FakeWeb()
    sock = FakeSocket(b.conn)
    real = web.chat_postMessage

    def slow_post(**kw):
        for listener in sock.socket_mode_request_listeners:   # an event arrives while posting
            listener(sock, SocketModeRequest.from_dict(dm_envelope("Ev5", "status?")))
        signal.raise_signal(signal.SIGTERM)
        return real(**kw)
    web.chat_postMessage = slow_post
    lines = []
    serve(repo.root, b.conn, web, sock, SocketModeResponse, once=True, emit=lambda **kv: lines.append(kv))
    assert [a[0] for a in sock.acks] == ["env-Ev5"] and len(sock.acks[0][1]) == 1   # persisted, then ACKed
    assert web.per_key() == {"k1": 1} and outbox(b.conn, "k2")["state"] == "pending"
    assert lines[-1]["reason"] == "signal"


def test_r7_a_rate_limit_defers_every_call_and_once_reports_it(repo):
    b, web, run_id, qid = real_bridge(repo)
    web.fail = api_error("ratelimited", 429, headers={"Retry-After": "30"})
    out = b.flush()
    assert out["pending"] == 1 and 25 <= out["deferred_s"] <= 30
    web.fail, n = None, len(web.calls)
    assert b.flush()["sent"] == 0 and len(web.calls) == n           # nothing before Retry-After passes
    b.hold_until = 0
    assert b.flush()["sent"] == 1

    web2 = FakeWeb()
    web2.fail = api_error("ratelimited", 429, headers={"Retry-After": "30"})
    b.recover("s2")
    lines = []
    assert serve(repo.root, b.conn, web2, FakeSocket(b.conn), SocketModeResponse, once=True,
                 emit=lambda **kv: lines.append(kv)) == 1
    assert lines[-1]["status"] == "stopped" and lines[-1]["ok"] is False
    assert lines[-1]["pending"] >= 1 and lines[-1]["deferred_s"] > 0


def test_r8_a_rejected_item_fails_alone_and_auth_errors_stop_serve(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    with store.tx(b.conn):
        for k in ("k1", "k2"):
            slack_bridge.enqueue(b.conn, k, None, None, "status", k)
    web = FakeWeb()
    real = web.chat_postMessage

    def post(**kw):
        if kw["metadata"]["event_payload"]["item_key"] == "k1":
            web.calls.append(("chat_postMessage", kw))
            raise api_error("invalid_blocks")
        return real(**kw)
    web.chat_postMessage = post
    lines = []
    assert serve(repo.root, b.conn, web, FakeSocket(b.conn), SocketModeResponse, once=True,
                 emit=lambda **kv: lines.append(kv)) == 0
    assert {"status": "failed", "item_key": "k1", "error": "invalid_blocks"} in lines
    assert (outbox(b.conn, "k1")["state"], outbox(b.conn, "k1")["error"]) == ("failed", "invalid_blocks")
    assert outbox(b.conn, "k2")["state"] == "sent"
    b.t = SlackTransport(web)
    assert b.flush()["sent"] == 0 and web.per_key()["k1"] == 1                       # never retried

    with store.tx(b.conn):
        slack_bridge.enqueue(b.conn, "k3", None, None, "status", "k3")
    web.fail = api_error("invalid_auth")
    with pytest.raises(MaestroError) as e:
        serve(repo.root, b.conn, web, FakeSocket(b.conn), SocketModeResponse, once=True, emit=lambda **kv: None)
    assert e.value.details["slack_error"] == "invalid_auth" and outbox(b.conn, "k3")["state"] == "pending"


@pytest.mark.parametrize("dm", [{"id": "C0", "is_im": False, "is_channel": True},
                                {"id": "D0", "is_im": True, "user": "U9"}])
def test_r9_serve_refuses_a_dm_channel_that_is_not_the_approvers_dm(repo, dm):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    web = FakeWeb()
    web.dm = dm
    sock = FakeSocket(b.conn)
    with pytest.raises(MaestroError) as e:
        serve(repo.root, b.conn, web, sock, SocketModeResponse, once=True, emit=lambda **kv: None)
    assert e.value.code == "slack_config_invalid" and web.calls == [("conversations_info", {"channel": "D0"})]
    assert sock.closed


def test_r10_tracebacks_are_redacted_in_logs(caplog):
    log = slack_bridge._logger()
    with caplog.at_level(logging.ERROR, logger="maestro.slack"):
        try:
            raise RuntimeError(f"auth failed for {BOT}")
        except RuntimeError:
            log.exception("connect failed")
        log.error("with stack %s", APP, stack_info=True)
    assert BOT not in caplog.text and APP not in caplog.text
    assert "RuntimeError: auth failed for [REDACTED]" in caplog.text and "Stack (most recent call last)" in caplog.text
