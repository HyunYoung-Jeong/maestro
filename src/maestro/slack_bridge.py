"""Fake-first Slack bridge (spec 4.7): event fixtures in, a durable outbox out.

`receive(event)` persists an inbound event (dedup by
`event_id`, or by user/message/action_id/action_ts for buttons) and ACKs; `process()` handles
persisted events: only the registered workspace, DM channel and approver count; bot messages,
edits and deletes never create decisions. Answers go through `questions.apply_answer` (the same
path as `flow decide --question`). Outgoing text is built from allowlisted fields and redacted.

The real transport (`SlackTransport`, Web API out) and `serve` (Socket Mode in) need the optional
`slack_sdk` (imported lazily) and are unverified against a live workspace until the real test
(ADR-0011). Tests use `FakeTransport` and stub clients.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import MaestroError
from . import questions, reviews, store
from .questions import redact

SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT NOT NULL UNIQUE,
  payload TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('received','done')),
  result TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slack_outbox (
  item_key TEXT PRIMARY KEY,           -- per question key / report key: one message each
  run_id TEXT,
  question_id TEXT,
  kind TEXT NOT NULL,                  -- question | reask | ack | resumed | stale | confirm | clarify | status | list | report
  text TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','sending','unknown','sent','cancelled')),
  option_version INTEGER,              -- question posts: the option set this message shows
  slack_ts TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""

STATUS_QUERIES = ("보고", "status", "어디까지")
SENDING_LEASE_S = 600   # a claimed post not finished within this is treated as an unknown outcome


class Disconnected(Exception):
    """The transport is down: nothing was sent; items stay pending."""


class Unknown(Exception):
    """The post may or may not have reached Slack; reconcile by item key before resending."""


class SlackTransport:
    """Real Web API transport (`slack_sdk.WebClient`; ADR-0011). Every post carries message metadata
    `maestro_item {item_key}`, so an unknown outcome is reconciled by key (`find`) before any repost."""

    def __init__(self, web):
        self.web = web

    def post(self, channel: str, text: str, thread_ts: str | None, item_key: str, buttons=None) -> str:
        kw = {"channel": channel, "text": text,
              "metadata": {"event_type": "maestro_item", "event_payload": {"item_key": item_key}}}
        if thread_ts:
            kw["thread_ts"] = thread_ts
        if buttons:  # Block Kit limits: section text 3000, button text 75, 25 elements per actions block
            kw["blocks"] = [{"type": "section", "text": {"type": "plain_text", "text": text[:3000]}},
                            {"type": "actions", "block_id": "maestro_choices", "elements": [
                                {"type": "button", "action_id": f"choose:{b['id']}"[:255],
                                 "text": {"type": "plain_text", "text": b["label"][:75]}, "value": b["value"]}
                                for b in buttons[:25]]}]
        return self._call(True, self.web.chat_postMessage, **kw)["ts"]

    def find(self, channel: str, item_key: str, thread_ts: str | None = None) -> str | None:
        """Recent messages (or the thread's replies) whose metadata carries `item_key`."""
        if thread_ts:
            resp = self._call(False, self.web.conversations_replies, channel=channel, ts=thread_ts,
                              include_all_metadata=True, limit=200)
        else:  # ponytail: newest 200 only; an unknown post older than that is reposted
            resp = self._call(False, self.web.conversations_history, channel=channel, include_all_metadata=True,
                              limit=200)
        for m in resp.get("messages") or []:
            meta = m.get("metadata") or {}
            if meta.get("event_type") == "maestro_item" and (meta.get("event_payload") or {}).get("item_key") == item_key:
                return m["ts"]
        return None

    @staticmethod
    def _call(may_post: bool, method, **kw):
        """Not sent -> Disconnected; maybe sent -> Unknown (reads never return Unknown); other API errors
        -> MaestroError with Slack's error code only (no request data, so never a token)."""
        from urllib.error import URLError
        from slack_sdk.errors import SlackApiError
        maybe = Unknown if may_post else Disconnected
        try:
            return method(**kw)
        except SlackApiError as e:
            status = getattr(e.response, "status_code", None)
            try:
                err = e.response.get("error")
            except Exception:  # noqa: BLE001  a non-JSON body
                err = None
            if err == "ratelimited" or status == 429:
                raise Disconnected() from None
            if isinstance(status, int) and status >= 500:
                raise maybe() from None
            raise MaestroError(f"Slack API error: {err or status}", code="slack_api_error",
                               slack_error=err, status=status) from None
        except URLError as e:
            if isinstance(e.reason, (socket.gaierror, ConnectionRefusedError)):
                raise Disconnected() from None  # no connection was made: nothing was sent
            raise maybe() from None
        except OSError:  # timeouts and resets after the request may have left
            raise maybe() from None


class FakeTransport(SlackTransport):
    """In-memory DM. `fail_next="unknown"` delivers but reports an unknown outcome."""

    def __init__(self):
        self.connected, self.fail_next, self.messages, self._n = True, None, [], 0

    def post(self, channel, text, thread_ts, item_key, buttons=None):
        if not self.connected:
            raise Disconnected()
        self._n += 1
        ts = f"{1000 + self._n}.000100"
        self.messages.append({"channel": channel, "text": text, "thread_ts": thread_ts, "ts": ts, "key": item_key,
                              "buttons": buttons})
        if self.fail_next == "unknown":
            self.fail_next = None
            raise Unknown()
        return ts

    def find(self, channel, item_key, thread_ts=None):
        if not self.connected:
            raise Disconnected()
        return next((m["ts"] for m in self.messages if m["key"] == item_key), None)


def load_identity(root: Path) -> dict:
    """Workspace/DM/approver ids from a local file OUTSIDE the project (`[slack] approver_config`).
    Tokens are never read here (only the transport would read one)."""
    rel = reviews.config(root).get("slack", {}).get("approver_config")
    if not rel:
        raise MaestroError("[slack] approver_config is not set", code="slack_unconfigured")
    path = (root / Path(rel).expanduser()).resolve()
    if path.is_relative_to(root.resolve()):
        raise MaestroError("the Slack approver config must live outside the project", code="slack_config_in_repo")
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError) as e:
        raise MaestroError(f"Slack approver config: {e}", code="slack_unconfigured") from None
    if not all(isinstance(doc.get(k), str) and doc[k] for k in ("workspace_id", "dm_channel", "approver_id")):
        raise MaestroError("Slack approver config needs workspace_id, dm_channel, approver_id",
                           code="slack_unconfigured")
    return {k: doc[k] for k in ("workspace_id", "dm_channel", "approver_id")}


def enqueue(conn, item_key: str, run_id: str | None, question_id: str | None, kind: str, text: str,
            option_version: int | None = None) -> bool:
    """Inside tx. One outbox item per key: re-enqueueing is a no-op."""
    return bool(conn.execute("INSERT OR IGNORE INTO slack_outbox (item_key, run_id, question_id, kind, text, state,"
                             " option_version, created_at, updated_at) VALUES (?,?,?,?,?, 'pending', ?, ?, ?)",
                             (item_key, run_id, question_id, kind, redact(text), option_version, store.now(),
                              store.now())).rowcount)


def question_key(conn, run_id: str, qid: str) -> str:
    project = store.get_run(conn, run_id)["project_id"]
    return f"{project}:{run_id}:{qid}"


def render_question(q) -> str:
    v = questions.view(q)
    cls = v["classification"] or {}
    lines = [f"{v['question_id']} · {v['issue']} · 결정 요청", v["text"]]
    lines += [f"{o['id']}. {o['label']}" for o in v["options"]]
    if cls.get("recommendation"):
        lines.append(f"추천: {cls['recommendation']}. {cls.get('reason', '')}".strip())
    lines.append("기다리는 작업: " + ", ".join(b["task_id"] for b in v["blocks"]))
    return "\n".join(lines)


class Bridge:
    def __init__(self, root: Path, conn, transport: SlackTransport):
        self.root, self.conn, self.t = root, conn, transport
        self.id = load_identity(root)

    # --- inbound -------------------------------------------------------------------------------
    def receive(self, event: dict) -> dict:
        """Persist, then ACK. Redelivery and double clicks hit the same key."""
        key = _dedup_key(event)
        with store.tx(self.conn):
            new = self.conn.execute("INSERT OR IGNORE INTO slack_inbox (dedup_key, payload, state, created_at)"
                                    " VALUES (?,?, 'received', ?)", (key, json.dumps(event), store.now())).rowcount
        return {"ack": True, "dedup_key": key, "duplicate": not new}

    def process(self) -> list[dict]:
        out = []
        for row in self.conn.execute("SELECT * FROM slack_inbox WHERE state='received' ORDER BY id").fetchall():
            try:
                result = self._handle(json.loads(row["payload"]), row["dedup_key"])
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                result = {"outcome": "invalid", "reason": f"malformed event: {type(e).__name__}: {e}"}
            with store.tx(self.conn):
                self.conn.execute("UPDATE slack_inbox SET state='done', result=? WHERE id=?",
                                  (json.dumps(result, ensure_ascii=False), row["id"]))
            out.append(result)
        return out

    def _posted(self, ts) -> dict | None:
        """The question message posted at `ts` (and the option version it shows), if any."""
        if not isinstance(ts, str) or not ts:
            return None
        row = self.conn.execute("SELECT run_id, question_id, option_version FROM slack_outbox WHERE kind='question'"
                                " AND state='sent' AND slack_ts=?", (ts,)).fetchone()
        return dict(row) if row else None

    def _handle(self, ev: dict, key: str) -> dict:
        who = _sender(ev)
        if who["bot"]:
            return {"outcome": "ignored", "reason": "bot"}
        if ev.get("type") != "block_actions" and not who["plain_message"]:
            return {"outcome": "ignored", "reason": "not a plain message (edit, delete or other event)"}
        if (who["team"], who["channel"], who["user"]) != (self.id["workspace_id"], self.id["dm_channel"],
                                                          self.id["approver_id"]):
            return {"outcome": "ignored", "reason": "not the registered workspace/DM/approver"}
        evidence = {"user": who["user"], "channel": who["channel"], "dedup_key": key}
        if ev.get("type") == "block_actions":
            act = ev["actions"][0]
            try:
                run_id, qid, ov, choice = act["value"].split("|")
                ov = int(ov)
            except (ValueError, KeyError, AttributeError):
                return {"outcome": "invalid", "reason": "malformed action value"}
            posted = self._posted((ev.get("message") or {}).get("ts"))
            if posted is None or (posted["run_id"], posted["question_id"]) != (run_id, qid):
                return {"outcome": "ignored", "reason": "button is not on a posted message of this question"}
            if posted["option_version"] != ov:
                return {"outcome": "invalid", "reason": "button option version differs from its message"}
            q = questions._q(self.conn, run_id, qid)
            evidence.update(action_id=act.get("action_id"), action_ts=act.get("action_ts"), option_version=ov,
                            label=next((o["label"] for o in json.loads(q["options"]) if o["id"] == choice), None))
            return self._apply(q, {"choice": choice, "option_version": ov}, key, evidence)
        msg = ev["event"]
        text = msg.get("text") or ""
        if not isinstance(text, str):
            raise TypeError("text is not a string")
        if any(s in text.lower() for s in STATUS_QUERIES):
            return self._status(key)
        posted = self._posted(msg.get("thread_ts"))
        if posted is None:
            return self._list(key)
        q = questions._q(self.conn, posted["run_id"], posted["question_id"])
        evidence.update(ts=msg.get("ts"), verbatim=text)
        option = questions.match_option(json.loads(q["options"]), text)
        if option is not None:  # judged against the option set of the message it replies to
            return self._apply(q, {"choice": option["id"], "option_version": posted["option_version"]}, key, evidence)
        qk = question_key(self.conn, q["run_id"], q["question_id"])
        cls = json.loads(q["classification"] or "{}")
        with store.tx(self.conn):
            store.append_event(self.conn, q["run_id"], "slack_message", {"question_id": q["question_id"],
                                                                         "kind": "clarify" if text.rstrip().endswith("?")
                                                                         else "confirm"})
            if text.rstrip().endswith("?"):  # a follow-up question: explain, keep the question open
                enqueue(self.conn, f"{qk}:clarify:{key}", q["run_id"], q["question_id"], "clarify",
                        f"{q['question_id']}: {cls.get('reason') or q['text']} (질문은 열려 있습니다)")
                return {"outcome": "clarify", "question_id": q["question_id"]}
            # ambiguous ("좋아") or new conditions: confirm the reading first, decide nothing
            enqueue(self.conn, f"{qk}:confirm:{key}", q["run_id"], q["question_id"], "confirm",
                    f"{q['question_id']}: 어느 선택인지 확인이 필요합니다. 선택지: "
                    + " / ".join(f"{o['id']}. {o['label']}" for o in json.loads(q["options"]))
                    + ". 버튼이나 선택지 문구로 답해 주세요.")
        return {"outcome": "confirm", "question_id": q["question_id"]}

    def _apply(self, q, answer: dict, key: str, evidence: dict) -> dict:
        res = questions.apply_answer(self.root, self.conn, q["run_id"], q["question_id"], answer, source="slack",
                                     answer_key=f"slack:{key}", evidence=evidence)
        qk = question_key(self.conn, q["run_id"], q["question_id"])
        with store.tx(self.conn):
            if res["outcome"] == "applied":  # 'answer received' and 'work resumed' are separate replies
                enqueue(self.conn, f"{qk}:ack", q["run_id"], q["question_id"], "ack",
                        f"답변 접수: {q['question_id']} = {res.get('choice')}")
                for r in res.get("resumed") or []:
                    enqueue(self.conn, f"{qk}:resumed:{r['task_id']}", q["run_id"], q["question_id"], "resumed",
                            f"작업 재개: {r['task_id']}")
            elif res["outcome"] == "held":
                enqueue(self.conn, f"{qk}:held:{key}", q["run_id"], q["question_id"], "ack",
                        f"{q['question_id']} 보류: 같은 스레드에서 다시 선택할 수 있습니다")
            elif res["outcome"] in ("stale", "invalid"):
                enqueue(self.conn, f"{qk}:stale:{key}", q["run_id"], q["question_id"], "stale",
                        f"{q['question_id']}: 적용하지 않았습니다 ({res['reason']})")
        return res

    def _status(self, key: str) -> dict:
        from . import reporting
        runs = [r["run_id"] for r in self.conn.execute("SELECT run_id FROM runs WHERE state NOT IN ('done',"
                                                       "'cancelled') AND plan_version IS NOT NULL ORDER BY created_at")]
        text = "\n\n".join(reporting.render(reporting.summary(self.root, self.conn, r)) for r in runs) or "진행 중인 run 없음"
        with store.tx(self.conn):
            enqueue(self.conn, f"status:{key}", None, None, "status", text)
        return {"outcome": "status", "runs": runs}

    def _list(self, key: str) -> dict:
        rows = self.conn.execute("SELECT run_id, question_id, issue FROM questions WHERE state IN ('open','held')"
                                 " AND route IN ('human','unclassified') ORDER BY created_at").fetchall()
        text = "어느 질문에 대한 답인지 알 수 없습니다. 열린 질문: " + (
            ", ".join(f"{r['question_id']} ({r['issue']})" for r in rows) or "없음")
        with store.tx(self.conn):
            enqueue(self.conn, f"list:{key}", None, None, "list", text)
        return {"outcome": "list", "open": [r["question_id"] for r in rows]}

    # --- outbound ------------------------------------------------------------------------------
    def sync(self) -> int:
        """Queue one parent message per open person-routed question (immediate decision request)."""
        n = 0
        with store.tx(self.conn):
            for q in self.conn.execute("SELECT q.* FROM questions q JOIN runs r USING (run_id) WHERE q.state='open'"
                                       " AND q.route IN ('human','unclassified') AND r.state NOT IN ('done','cancelled')"
                                       ).fetchall():
                qk = question_key(self.conn, q["run_id"], q["question_id"])
                n += enqueue(self.conn, f"{qk}:ask:v{q['option_version']}", q["run_id"], q["question_id"],
                             "question", render_question(q), q["option_version"])
        return n

    def recover(self, reconnect_id: str) -> int:
        """After a disconnect: replies may have been missed, so ask again in the same thread."""
        n = 0
        with store.tx(self.conn):
            for q in self.conn.execute("SELECT * FROM questions WHERE state='open' AND slack_ts IS NOT NULL").fetchall():
                qk = question_key(self.conn, q["run_id"], q["question_id"])
                n += enqueue(self.conn, f"{qk}:reask:{reconnect_id}", q["run_id"], q["question_id"], "reask",
                             f"{q['question_id']}: 연결이 끊긴 동안 답을 놓쳤을 수 있습니다. 다시 답해 주세요.")
        return n

    def flush(self) -> dict:
        sent = cancelled = 0
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SENDING_LEASE_S)).isoformat(timespec="seconds")
        with store.tx(self.conn):  # a claim older than the lease: its flusher died mid-post -> reconcile by key
            self.conn.execute("UPDATE slack_outbox SET state='unknown', updated_at=? WHERE state='sending' AND"
                              " updated_at<?", (store.now(), cutoff))
        for item in self.conn.execute("SELECT * FROM slack_outbox WHERE state IN ('pending','unknown')"
                                      " ORDER BY created_at, rowid").fetchall():
            with store.tx(self.conn):  # claim first: a concurrent flusher can never post the same item
                if not self.conn.execute("UPDATE slack_outbox SET state='sending', updated_at=? WHERE item_key=? AND"
                                         " state=?", (store.now(), item["item_key"], item["state"])).rowcount:
                    continue
                q = (self.conn.execute("SELECT * FROM questions WHERE run_id=? AND question_id=?",
                                       (item["run_id"], item["question_id"])).fetchone() if item["question_id"] else None)
                if item["kind"] in ("question", "reask") and (q is None or q["state"] != "open"):
                    # answered in the terminal, cancelled or superseded meanwhile: never ask again
                    self.conn.execute("UPDATE slack_outbox SET state='cancelled', updated_at=? WHERE item_key=?",
                                      (store.now(), item["item_key"]))
                    cancelled += 1
                    continue
            thread = q["slack_ts"] if q is not None and item["kind"] != "question" else None
            buttons = _buttons(q, item) if item["kind"] == "question" else None
            try:
                ts = self.t.find(self.id["dm_channel"], item["item_key"], thread) if item["state"] == "unknown" else None
                ts = ts or self.t.post(self.id["dm_channel"], item["text"], thread, item["item_key"], buttons)
            except Disconnected:
                self._set(item, item["state"])  # back to where it was; nothing was sent
                break
            except Unknown:
                self._set(item, "unknown")
                continue
            self._set(item, "sent", ts)
            sent += 1
        return {"sent": sent, "cancelled": cancelled,
                "pending": self.conn.execute("SELECT COUNT(*) FROM slack_outbox WHERE state IN ('pending','unknown',"
                                             "'sending')").fetchone()[0]}

    def _set(self, item, state: str, ts: str | None = None) -> None:
        with store.tx(self.conn):
            self.conn.execute("UPDATE slack_outbox SET state=?, slack_ts=COALESCE(?, slack_ts), attempts=attempts+1,"
                              " updated_at=? WHERE item_key=?", (state, ts, store.now(), item["item_key"]))
            if state == "sent" and item["kind"] == "question":
                self.conn.execute("UPDATE questions SET slack_ts=? WHERE run_id=? AND question_id=?",
                                  (ts, item["run_id"], item["question_id"]))


def _buttons(q, item) -> list[dict] | None:
    """One button per option of the version this message shows; the value is what `_handle` parses."""
    if q["option_version"] != item["option_version"]:
        return None  # the option set moved on: text only, a newer ask item carries the buttons
    return [{"id": o["id"], "label": redact(f"{o['id']}. {o['label']}"),
             "value": f"{q['run_id']}|{q['question_id']}|{item['option_version']}|{o['id']}"}
            for o in json.loads(q["options"])]


def _dedup_key(ev: dict) -> str:
    if ev.get("type") == "block_actions":
        a = (ev.get("actions") or [{}])[0]
        return "action:" + "|".join(str(x) for x in ((ev.get("user") or {}).get("id"),
                                                     (ev.get("message") or {}).get("ts"), a.get("action_id"),
                                                     a.get("action_ts")))
    if not ev.get("event_id"):
        raise MaestroError("event without event_id", code="invalid_event")
    return f"event:{ev['event_id']}"


def _sender(ev: dict) -> dict:
    if ev.get("type") == "block_actions":
        user = ev.get("user") or {}
        return {"team": (ev.get("team") or {}).get("id"), "channel": (ev.get("channel") or {}).get("id"),
                "user": user.get("id"), "bot": user.get("is_bot") is True or _has_bot_id(ev), "plain_message": False}
    m = ev.get("event") or {}
    plain = m.get("type") == "message" and "subtype" not in m and "edited" not in m
    return {"team": ev.get("team_id"), "channel": m.get("channel"), "user": m.get("user"),
            "bot": _has_bot_id(ev), "plain_message": plain}


def _has_bot_id(obj) -> bool:
    if isinstance(obj, dict):
        return "bot_id" in obj or any(_has_bot_id(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_bot_id(v) for v in obj)
    return False


def cancel_run(conn, run_id: str) -> int:
    """Inside tx (run cancel): unsent questions/re-asks of the run never go out; replies to the
    approver (stale/ack/...) still do."""
    return conn.execute("UPDATE slack_outbox SET state='cancelled', updated_at=? WHERE run_id=? AND state IN"
                        " ('pending','unknown') AND kind IN ('question','reask')", (store.now(), run_id)).rowcount



# --- real Slack: tokens, Socket Mode envelopes, `flow slack serve` (ADR-0011) ----------------------
TOKENS = (("MAESTRO_SLACK_BOT_TOKEN", "bot_token_keychain", "maestro-slack-bot", "xoxb-"),
          ("MAESTRO_SLACK_APP_TOKEN", "app_token_keychain", "maestro-slack-app", "xapp-"))
TICK_EVERY_S = 60  # how often `reporting.tick` runs; it applies `[reporting] interval_minutes` itself
MESSAGE_FIELDS = ("type", "subtype", "channel", "channel_type", "user", "text", "ts", "thread_ts", "edited", "bot_id")


def tokens(root: Path) -> tuple[str, str]:
    """(bot, app) tokens: environment first, else the login Keychain (account `maestro`). A token is
    never logged, stored or put in an error message."""
    import os
    import subprocess
    cfg = reviews.config(root).get("slack", {})
    out = []
    for env, key, default, prefix in TOKENS:
        value, service = os.environ.get(env), cfg.get(key, default)
        if not value:
            if not isinstance(service, str) or not service:
                raise MaestroError(f"[slack] {key} must be a Keychain service name", code="invalid_config")
            r = subprocess.run(["security", "find-generic-password", "-a", "maestro", "-s", service, "-w"],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise MaestroError(f"no Slack token in the login Keychain (account maestro, service {service})",
                                   code="slack_token_missing", service=service)
            value = r.stdout.strip()
        if not value.startswith(prefix):
            raise MaestroError(f"the Slack token from {env if os.environ.get(env) else service} is not a {prefix}"
                               " token", code="slack_token_invalid")
        out.append(value)
    return out[0], out[1]


def to_event(req_type: str, payload) -> dict | None:
    """A Socket Mode envelope -> the event dict `Bridge.receive` expects, or None (acknowledge, ignore).
    Allowlisted fields only: the verification token, response_url and the bot's own message body
    (whose `bot_id` would mark every click as a bot's) are dropped."""
    if not isinstance(payload, dict):
        return None
    if req_type == "events_api" and payload.get("type") == "event_callback":
        ev = payload.get("event") or {}
        return {"type": "event_callback", "event_id": payload.get("event_id"), "team_id": payload.get("team_id"),
                "event": {k: ev[k] for k in MESSAGE_FIELDS if k in ev}}
    if req_type == "interactive" and payload.get("type") == "block_actions":
        user, container = payload.get("user") or {}, payload.get("container") or {}
        return {"type": "block_actions", "team": {"id": (payload.get("team") or {}).get("id")},
                "user": {"id": user.get("id"), **({"is_bot": user["is_bot"]} if "is_bot" in user else {})},
                "channel": {"id": (payload.get("channel") or {}).get("id") or container.get("channel_id")},
                "message": {"ts": (payload.get("message") or {}).get("ts") or container.get("message_ts")},
                "actions": [{k: a.get(k) for k in ("action_id", "value", "action_ts")}
                            for a in payload.get("actions") or [] if isinstance(a, dict)]}
    return None


def _sdk():
    try:
        from slack_sdk import WebClient
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
    except ImportError:
        raise MaestroError("slack_sdk is not installed: pip install 'maestro-runtime[slack]'"
                           " (in this repo: .venv/bin/pip install -e '.[slack]')", code="slack_sdk_missing") from None
    return WebClient, SocketModeClient, SocketModeResponse


def _logger():
    import logging

    class Redact(logging.Filter):
        def filter(self, record):
            record.msg, record.args = redact(record.getMessage()), ()
            return True
    log = logging.getLogger("maestro.slack")
    if not log.filters:
        log.addFilter(Redact())
    return log


def serve_cli(root: Path, conn, seconds: float | None, once: bool) -> int:
    WebClient, SocketModeClient, Response = _sdk()
    load_identity(root)  # fail before touching the Keychain
    bot, app = tokens(root)
    log = _logger()
    web = WebClient(token=bot, logger=log, retry_handlers=[])  # no silent re-POST of a message
    sm = SocketModeClient(app_token=app, web_client=web, logger=log)
    del bot, app
    return serve(root, conn, web, sm, Response, seconds, once)


def serve(root: Path, conn, web, sm, response_cls, seconds: float | None = None, once: bool = False,
          emit=None) -> int:
    """Socket Mode in -> durable inbox (ACK after persisting) -> process -> sync -> report tick -> flush.
    A new Socket Mode session (startup or reconnect) re-asks open questions: replies may have been missed."""
    import queue
    import signal
    import time
    from . import reporting
    emit = emit or (lambda **kv: print(redact(json.dumps(kv, ensure_ascii=False, default=str)), flush=True))
    inbox: queue.Queue = queue.Queue()
    sm.socket_mode_request_listeners.append(lambda client, req: inbox.put(req))  # SDK worker thread: queue only
    stop = []
    old = {sig: signal.signal(sig, lambda *_: stop.append(sig)) for sig in (signal.SIGINT, signal.SIGTERM)}
    end = time.monotonic() + seconds if seconds else None
    session, last_tick = None, None
    try:
        b = Bridge(root, conn, SlackTransport(web))
        try:
            sm.connect()
        except Exception as e:  # noqa: BLE001  SlackApiError/OSError: report the kind, never the request
            err = getattr(getattr(e, "response", None), "get", lambda _k: None)("error")
            raise MaestroError(f"Socket Mode connect failed: {err or type(e).__name__}",
                               code="slack_connect_failed") from None
        while True:
            sid = sm.session_id()
            if sid and sid != session:
                emit(status="connected", session=sid, reasked=b.recover(f"session:{sid}"))
                session = sid
            received = _drain(inbox, sm, b, response_cls, emit, 1.0)
            processed = b.process()
            synced = b.sync()
            reports = []
            if last_tick is None or time.monotonic() - last_tick >= TICK_EVERY_S:
                last_tick = time.monotonic()
                for (run_id,) in conn.execute("SELECT run_id FROM runs WHERE state != 'cancelled' ORDER BY created_at"):
                    if (r := reporting.tick(root, conn, run_id)) is not None:
                        reports.append(f"{run_id}:{r['report_key']}")
            flushed = b.flush()
            if received or processed or synced or reports or flushed["sent"] or flushed["cancelled"]:
                emit(status="tick", received=received, outcomes=[r.get("outcome") for r in processed],
                     queued=synced, reports=reports, connected=sm.is_connected(), **flushed)
            if once or stop or (end is not None and time.monotonic() >= end):
                break
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
        sm.close()
    emit(ok=True, status="stopped", reason="signal" if stop else "once" if once else "seconds")
    return 0


def _drain(inbox, sm, b: Bridge, response_cls, emit, wait: float) -> int:
    """Persist every queued envelope, then ACK it. A failed persist is not ACKed, so Slack redelivers."""
    import queue
    n = 0
    while True:
        try:
            req = inbox.get(timeout=wait) if n == 0 and wait else inbox.get_nowait()
        except queue.Empty:
            return n
        n += 1
        ev = to_event(req.type, req.payload)
        if ev is not None:
            try:
                b.receive(ev)
            except MaestroError as e:  # can never be persisted (no event_id): ACK and drop
                emit(status="dropped", envelope_type=req.type, reason=e.code)
        sm.send_socket_mode_response(response_cls(envelope_id=req.envelope_id))
