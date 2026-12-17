"""Real Slack transport and `slack serve` against stub WebClient / Socket Mode clients (no network).
The payload shapes below follow Slack's documented events_api / block_actions envelopes; the exact
live fields are unverified until the real test (ADR-0011)."""

import json
import logging
import subprocess
import sys
from urllib.error import URLError

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from maestro import MaestroError, questions, slack_bridge, store
from maestro.cli import main
from maestro.slack_bridge import Disconnected, SlackTransport, Unknown, serve, to_event

from test_questions import HUMAN, ask, budget_exhausted_run, classify_as, count, resumed_events
from test_slack_bridge import IDENT, bridge

BOT = "xoxb-" + "1111111111-2222222222-FAKEFAKEFAKEFAKE"
APP = "xapp-" + "1-A0FAKE-3333333333-fakefakefakefake"


class Resp(dict):
    status_code = 200


def api_error(error, status=200, **extra):
    r = Resp(ok=False, error=error, **extra)
    r.status_code = status
    return SlackApiError("The request to the Slack API failed.", r)


class FakeWeb:
    def __init__(self):
        self.calls, self.posted, self.fail = [], [], None

    def chat_postMessage(self, **kw):
        self.calls.append(("chat_postMessage", kw))
        if self.fail:
            raise self.fail
        ts = f"{1700000000 + len(self.posted)}.000100"
        self.posted.append({**kw, "ts": ts})
        return Resp(ok=True, ts=ts)

    def _search(self, name, kw, msgs):
        self.calls.append((name, kw))
        if self.fail:
            raise self.fail
        return Resp(ok=True, messages=[{"ts": m["ts"], **({"metadata": m["metadata"]} if kw.get(
            "include_all_metadata") else {})} for m in msgs])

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
    assert b.flush()["sent"] == 1 and len(web.posted) == 1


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
    assert [p["thread_ts"] for p in web.posted if p.get("thread_ts")][-2:] == [parent, parent]  # ack + resumed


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
    assert len(web.posted) == n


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


def test_missing_slack_sdk_is_a_clear_error(repo, monkeypatch, capsys):
    bridge(repo, store.connect(repo.root / ".maestro"))
    monkeypatch.setitem(sys.modules, "slack_sdk", None)
    capsys.readouterr()
    assert main(["slack", "serve", "--once"]) == 1
    err = json.loads(capsys.readouterr().out)["error"]
    assert err["code"] == "slack_sdk_missing" and "maestro-runtime[slack]" in err["message"]
