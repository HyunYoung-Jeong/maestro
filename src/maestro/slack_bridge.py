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
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import MaestroError
from . import autopilot, neon_chat, questions, reviews, store
from .questions import redact

SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT NOT NULL UNIQUE,
  payload TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('received','done')),
  result TEXT,
  context TEXT,                       -- with voice: what the message is read against, as of receipt
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slack_outbox (
  item_key TEXT PRIMARY KEY,           -- per question key / report key: one message each
  run_id TEXT,
  question_id TEXT,
  kind TEXT NOT NULL,                  -- question | reask | ack | resumed | stale | confirm | clarify | status | list | report
  text TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','sending','unknown','sent','cancelled','failed')),
  option_version INTEGER,              -- question posts: the option set this message shows
  slack_ts TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  channel TEXT,                        -- where the last post attempt went; an unknown outcome is
  thread_ts TEXT,                      --   reconciled there, not in the question's current thread
  first_attempt_at REAL,               -- epoch of the first post attempt: `oldest` for reconciliation
  unknown_at REAL,                     -- epoch the outcome became unknown (grace before a repost)
  error TEXT,                          -- Slack's error code of a definite rejection (state failed)
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""

STATUS_QUERIES = ("보고", "status", "어디까지")
NO_RUN_TEXT = "지금 진행 중인 작업도, 기다리는 결정도 없습니다."
UNKNOWN_THREAD_TEXT = "어느 메시지에 대한 답인지 찾지 못했어요. 결정은 질문 메시지의 스레드에서 답해 주세요."
UNRESOLVED_WAIT_S = 600  # a reply waits at most this long for an unknown post to be reconciled
SENDING_LEASE_S = 600   # a claimed post not finished within this is treated as an unknown outcome
UNKNOWN_GRACE_S = 60    # an unknown post may still be in flight: no repost before this, even if `find` is empty
FIND_MAX_PAGES = 10     # reconciliation reads at most this many pages; beyond that the outcome stays unknown
FIND_SKEW_S = 300       # `oldest` margin below the first attempt (local clock vs Slack's ts)
RATELIMIT_DEFAULT_S = 30  # a 429 without Retry-After
AUTH_ERRORS = frozenset({"invalid_auth", "account_inactive", "token_revoked", "not_authed", "missing_scope"})


class Disconnected(Exception):
    """The transport is down: nothing was sent; items stay pending. `retry_after` (s): rate limited."""

    def __init__(self, retry_after: float | None = None):
        super().__init__()
        self.retry_after = retry_after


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

    def find(self, channel: str, item_key: str, thread_ts: str | None = None, oldest: str | None = None) -> str | None:
        """The message (history, or the thread's replies) whose metadata carries `item_key`; None only when
        every page was read. A lookup that cannot finish raises Unknown (page cap) or Disconnected."""
        for m in self.messages(channel, thread_ts, oldest):
            if item_key_of(m) == item_key:
                return m["ts"]
        return None

    def messages(self, channel: str, thread_ts: str | None = None, oldest: str | None = None):
        """Every message (with metadata) since `oldest`, following `next_cursor` for up to FIND_MAX_PAGES."""
        method = self.web.conversations_replies if thread_ts else self.web.conversations_history
        kw = {"channel": channel, "include_all_metadata": True, "limit": 200,
              **({"ts": thread_ts} if thread_ts else {}), **({"oldest": oldest} if oldest else {})}
        for _ in range(FIND_MAX_PAGES):
            resp = self._call(False, method, **kw)
            yield from resp.get("messages") or []
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return
            kw["cursor"] = cursor
        raise Unknown()  # not every page was read: absence is not proven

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
                headers = getattr(e.response, "headers", None) or {}
                after = next((headers[k] for k in ("Retry-After", "retry-after") if k in headers), None)
                try:
                    after = float(after)
                except (TypeError, ValueError):
                    after = RATELIMIT_DEFAULT_S
                raise Disconnected(after) from None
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

    def find(self, channel, item_key, thread_ts=None, oldest=None):
        if not self.connected:
            raise Disconnected()
        return next((m["ts"] for m in self.messages if m["key"] == item_key), None)


def item_key_of(message: dict) -> str | None:
    meta = message.get("metadata") or {}
    return (meta.get("event_payload") or {}).get("item_key") if meta.get("event_type") == "maestro_item" else None


def _redact_obj(obj):
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return obj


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
            option_version: int | None = None, thread_ts: str | None = None) -> bool:
    """Inside tx. One outbox item per key: re-enqueueing is a no-op. `thread_ts`: post in that thread
    (a reply where the person wrote), else in its question's current thread."""
    return bool(conn.execute("INSERT OR IGNORE INTO slack_outbox (item_key, run_id, question_id, kind, text, state,"
                             " option_version, thread_ts, created_at, updated_at) VALUES (?,?,?,?,?, 'pending', ?,"
                             " ?, ?, ?)", (item_key, run_id, question_id, kind, redact(text), option_version, thread_ts,
                                           store.now(), store.now())).rowcount)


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
        self.voice = neon_chat.enabled(root)  # Slack as a conversation with Neon (ADR-0020)
        self.hold_until = 0.0  # epoch: no outbound call before this (Slack's Retry-After)

    # --- inbound -------------------------------------------------------------------------------
    def receive(self, event: dict) -> dict:
        """Persist, then ACK. Redelivery and double clicks hit the same key. Tokens are redacted before
        anything is stored; an event that can never count (bot, edit, other workspace/DM/user) keeps only
        its outcome, never its body."""
        key = _dedup_key(event)
        try:
            gate = self._gate(event)
        except (KeyError, TypeError, AttributeError):  # malformed: stored (redacted), marked invalid by process
            gate = None
        payload = {"type": event.get("type"), "stub": gate} if gate else _redact_obj(event)
        with store.tx(self.conn):
            ctx = json.dumps(neon_chat.receipt(self.conn)) if self.voice and not gate else None
            new = self.conn.execute("INSERT OR IGNORE INTO slack_inbox (dedup_key, payload, state, context,"
                                    " created_at) VALUES (?,?, 'received', ?, ?)",
                                    (key, json.dumps(payload), ctx, store.now())).rowcount
        return {"ack": True, "dedup_key": key, "duplicate": not new}

    def process(self) -> list[dict]:
        out = []
        for row in self.conn.execute("SELECT * FROM slack_inbox WHERE state='received' ORDER BY id").fetchall():
            try:
                result = self._handle(json.loads(row["payload"]), row["dedup_key"])
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                result = {"outcome": "invalid", "reason": f"malformed event: {type(e).__name__}: {e}"}
            if result is None:  # its question post is still being reconciled: keep it for a later pass
                continue
            with store.tx(self.conn):
                self.conn.execute("UPDATE slack_inbox SET state='done', result=? WHERE id=?",
                                  (json.dumps(result, ensure_ascii=False), row["id"]))
            out.append(result)
        return out

    def _posted(self, ts) -> dict | None:
        """The question message posted at `ts` (and the option version it shows), if any."""
        if not isinstance(ts, str) or not ts:
            return None
        row = self.conn.execute("SELECT item_key, kind, run_id, question_id, option_version FROM slack_outbox WHERE"
                                " kind IN ('question','proposal') AND state='sent' AND slack_ts=?", (ts,)).fetchone()
        return dict(row) if row else None

    def _proposal_in(self, thread: str) -> dict | None:
        row = self.conn.execute("SELECT item_key, kind, run_id, question_id, option_version FROM slack_outbox WHERE"
                                " kind='proposal' AND state='sent' AND thread_ts=? ORDER BY updated_at DESC, rowid DESC"
                                " LIMIT 1", (thread,)).fetchone()
        return dict(row) if row else None

    def _posted_question(self, run_id: str, qid: str) -> dict | None:
        row = self.conn.execute("SELECT item_key, kind, run_id, question_id, option_version FROM slack_outbox WHERE"
                                " kind='question' AND state='sent' AND run_id=? AND question_id=? ORDER BY updated_at"
                                " DESC, rowid DESC LIMIT 1", (run_id, qid)).fetchone()
        return dict(row) if row else None

    def _unresolved(self, run_id: str | None = None, qid: str | None = None) -> bool:
        """A post whose outcome is not known yet (being posted, or unknown): Slack may have published it, so a
        click or reply on it can arrive before we learn its ts. With `run_id`: that question's posts."""
        sql = "SELECT 1 FROM slack_outbox WHERE state IN ('sending','unknown')"
        args = ()
        if run_id is not None:
            sql, args = sql + " AND kind IN ('question','proposal') AND run_id=? AND question_id=?", (run_id, qid)
        return self.conn.execute(sql + " LIMIT 1", args).fetchone() is not None

    def _waited(self, key: str) -> bool:
        """True once a message has waited UNRESOLVED_WAIT_S for its thread's post to be known."""
        row = self.conn.execute("SELECT created_at FROM slack_inbox WHERE dedup_key=?", (key,)).fetchone()
        return row is not None and (datetime.now(timezone.utc) - datetime.fromisoformat(row[0])).total_seconds() \
            >= UNRESOLVED_WAIT_S

    def _gate(self, ev: dict) -> dict | None:
        """The outcome of an event that can never count, or None."""
        who = _sender(ev)
        if who["bot"]:
            return {"outcome": "ignored", "reason": "bot"}
        if ev.get("type") != "block_actions" and not who["plain_message"]:
            return {"outcome": "ignored", "reason": "not a plain message (edit, delete or other event)"}
        if (who["team"], who["channel"], who["user"]) != (self.id["workspace_id"], self.id["dm_channel"],
                                                          self.id["approver_id"]):
            return {"outcome": "ignored", "reason": "not the registered workspace/DM/approver"}
        return None

    def _handle(self, ev: dict, key: str) -> dict | None:
        """The outcome, or None: defer (the question post it refers to is still unresolved)."""
        if "stub" in ev:  # stored by `receive` without its body
            return ev["stub"]
        if (gate := self._gate(ev)) is not None:
            return gate
        who = _sender(ev)
        evidence = {"user": who["user"], "channel": who["channel"], "dedup_key": key}
        if ev.get("type") == "block_actions":
            act = ev["actions"][0]
            try:
                run_id, qid, ov, choice = act["value"].split("|")
                ov = int(ov)
            except (ValueError, KeyError, AttributeError):
                return {"outcome": "invalid", "reason": "malformed action value"}
            posted = self._posted((ev.get("message") or {}).get("ts"))
            if posted is None and self._unresolved(run_id, qid):
                return None
            if posted is None or (posted["run_id"], posted["question_id"]) != (run_id, qid):
                return {"outcome": "ignored", "reason": "button is not on a posted message of this question"}
            if posted["option_version"] != ov:
                return {"outcome": "invalid", "reason": "button option version differs from its message"}
            if posted["kind"] == "proposal":  # Neon's reading, confirmed by this click
                offer = neon_chat.proposal(self.conn, posted["item_key"]) or {}
                if offer.get("choice") != choice:
                    return {"outcome": "invalid", "reason": "button is not the option this message proposed"}
                evidence["interpreted_by"] = {"role": neon_chat.ROLE, "attempt_id": offer.get("attempt_id"),
                                              "verbatim": offer.get("verbatim")}
            q = questions._q(self.conn, run_id, qid)
            evidence.update(action_id=act.get("action_id"), action_ts=act.get("action_ts"), option_version=ov,
                            label=next((o["label"] for o in json.loads(q["options"]) if o["id"] == choice), None))
            return self._apply(q, {"choice": choice, "option_version": ov}, key, evidence)
        msg = ev["event"]
        text = msg.get("text") or ""
        if not isinstance(text, str):
            raise TypeError("text is not a string")
        thread = msg.get("thread_ts")
        posted = self._posted(thread)
        if posted is None and thread:  # a thread holding a proposal (e.g. a report's): about that decision
            posted = self._proposal_in(thread)
        if posted is not None and posted["kind"] == "proposal":  # a reply under a proposal: about its question
            posted = self._posted_question(posted["run_id"], posted["question_id"]) or posted
        parent = self.conn.execute("SELECT run_id FROM slack_outbox WHERE state='sent' AND slack_ts=?",
                                   (thread,)).fetchone() if thread else None
        if posted is None and parent is None and thread and self._unresolved() and not self._waited(key):
            return None  # maybe a reply to a post whose outcome is not known yet (bounded wait)
        if posted is None and self.voice and thread and parent is None:  # a thread we cannot place: decide nothing
            with store.tx(self.conn):
                enqueue(self.conn, f"chat:{key}", None, None, "chat", UNKNOWN_THREAD_TEXT, thread_ts=thread)
            return {"outcome": "unknown_thread"}
        if posted is None and self.voice:  # Neon answers anything said outside a decision's thread
            return neon_chat.take(self.conn, key, text, {**evidence, "ts": msg.get("ts"), "thread_ts": thread},
                                  parent["run_id"] if parent is not None else None)
        if posted is None and any(s in text.lower() for s in STATUS_QUERIES):  # a reply to a question stays its own
            return self._status(key)
        if posted is None:
            return self._list(key)
        q = questions._q(self.conn, posted["run_id"], posted["question_id"])
        evidence.update(ts=msg.get("ts"), verbatim=text)
        opts = json.loads(q["options"])
        if not opts and text.strip() and not text.rstrip().endswith("?"):  # a free-text question: the reply is the answer
            return self._apply(q, {"answer": text.strip(), "option_version": posted["option_version"]}, key, evidence)
        option = questions.match_option(opts, text)
        if option is not None:  # judged against the option set of the message it replies to
            return self._apply(q, {"choice": option["id"], "option_version": posted["option_version"]}, key, evidence)
        if self.voice:  # a question about it, or an answer in other words: Neon reads it, the runtime applies
            return neon_chat.take(self.conn, key, text, {**evidence, "option_version": posted["option_version"],
                                                         "thread_ts": thread},
                                  q["run_id"], q["question_id"], posted["option_version"])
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
            if res["outcome"] == "applied":  # 'answer received' now; 'work resumed' only once work starts (autopilot)
                waiting = "후속 작업 대기 중, 실제로 시작되면 알려 드립니다" if res.get("resumed") or \
                    res.get("run_state") not in ("needs_decision", "done", "cancelled") else "다른 결정을 기다립니다"
                enqueue(self.conn, f"{qk}:ack", q["run_id"], q["question_id"], "ack",
                        f"답변 접수: {q['question_id']} = {res.get('choice') or '자유 답변'} ({waiting})")
            elif res["outcome"] == "held":
                enqueue(self.conn, f"{qk}:held:{key}", q["run_id"], q["question_id"], "ack",
                        f"{q['question_id']} 보류: 같은 스레드에서 다시 선택할 수 있습니다")
            elif res["outcome"] == "duplicate" and not res.get("duplicate") and \
                    res.get("choice") != answer.get("choice"):  # decided another way before this click
                enqueue(self.conn, f"{qk}:stale:{key}", q["run_id"], q["question_id"], "stale",
                        f"{q['question_id']}: 이미 다른 선택({res.get('choice') or '자유 답변'})으로 정해져 있어 적용하지 않았습니다")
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

    def flush(self, between=None) -> dict:
        """Post pending items, reconcile unknown ones. `between()` runs before each item (serve: persist and
        ACK inbound events); it returns True to stop posting. After a 429 nothing is called before
        Retry-After passes (`deferred_s`)."""
        sent = cancelled = 0
        failed = []
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SENDING_LEASE_S)).isoformat(timespec="seconds")
        with store.tx(self.conn):  # a claim older than the lease: its flusher died mid-post -> reconcile by key
            self.conn.execute("UPDATE slack_outbox SET state='unknown', unknown_at=0, updated_at=? WHERE"
                              " state='sending' AND updated_at<?", (store.now(), cutoff))
        items = [] if time.time() < self.hold_until else self.conn.execute(
            "SELECT * FROM slack_outbox WHERE state IN ('pending','unknown') ORDER BY created_at, rowid").fetchall()
        for item in items:
            if between is not None and between():
                break
            with store.tx(self.conn):  # claim first: a concurrent flusher can never post the same item
                if not self.conn.execute("UPDATE slack_outbox SET state='sending', first_attempt_at=COALESCE("
                                         "first_attempt_at, ?), updated_at=? WHERE item_key=? AND state=?",
                                         (time.time(), store.now(), item["item_key"], item["state"])).rowcount:
                    continue
                q = (self.conn.execute("SELECT * FROM questions WHERE run_id=? AND question_id=?",
                                       (item["run_id"], item["question_id"])).fetchone() if item["question_id"] else None)
                if item["kind"] in ("question", "reask") and (q is None or q["state"] != "open"):
                    # answered in the terminal, cancelled or superseded meanwhile: never ask again
                    self.conn.execute("UPDATE slack_outbox SET state='cancelled', updated_at=? WHERE item_key=?",
                                      (store.now(), item["item_key"]))
                    cancelled += 1
                    continue
                text = neon_chat.awaiting(self.conn, item) if self.voice else item["text"]
                if text is None:  # Neon is still writing it; later items wait too, so the order holds
                    self.conn.execute("UPDATE slack_outbox SET state='pending', updated_at=? WHERE item_key=?",
                                      (store.now(), item["item_key"]))
                    break
                if item["state"] == "unknown" and item["channel"]:  # reconcile where the lost attempt went
                    channel, thread = item["channel"], item["thread_ts"]
                else:
                    channel = self.id["dm_channel"]
                    thread = item["thread_ts"] or (q["slack_ts"] if q is not None and item["kind"] != "question"
                                                   else None)
                    self.conn.execute("UPDATE slack_outbox SET channel=?, thread_ts=? WHERE item_key=?",
                                      (channel, thread, item["item_key"]))
            buttons = _buttons(q, item) if item["kind"] == "question" else \
                _confirm(self.conn, q, item) if item["kind"] == "proposal" else None
            if item["kind"] == "proposal" and buttons is None:  # decided or changed meanwhile: say so instead
                text = text.replace(neon_chat.CONFIRM_HINT, neon_chat.EXPIRED)
            first = item["first_attempt_at"]
            posting = False
            try:
                ts = None
                if item["state"] == "unknown":
                    ts = self.t.find(channel, item["item_key"], thread,
                                     f"{first - FIND_SKEW_S:.6f}" if first else None)
                    if ts is None and time.time() - (item["unknown_at"] or 0) < UNKNOWN_GRACE_S:
                        self._set(item, "unknown")  # the lost request may still land: look again later
                        continue
                if ts is None:
                    posting = True
                    ts = self.t.post(channel, text, thread, item["item_key"], buttons)
            except Disconnected as e:
                self._set(item, item["state"])  # back to where it was; nothing was sent
                if e.retry_after:
                    self.hold_until = time.time() + e.retry_after
                break
            except Unknown:
                self._set(item, "unknown", unknown_at=time.time() if posting else None)
                continue
            except MaestroError as e:
                err = e.details.get("slack_error") if e.code == "slack_api_error" else None
                if e.code != "slack_api_error" or err in AUTH_ERRORS:
                    self._set(item, item["state"])  # nothing posted; stop serving (auth/scope is not per item)
                    raise
                with store.tx(self.conn):  # a definite rejection of this item: never retried
                    self.conn.execute("UPDATE slack_outbox SET state='failed', error=?, attempts=attempts+1,"
                                      " updated_at=? WHERE item_key=?",
                                      (str(err or e.details.get("status")), store.now(), item["item_key"]))
                failed.append({"item_key": item["item_key"], "error": str(err or e.details.get("status"))})
                continue
            self._set(item, "sent", ts)
            sent += 1
        return {"sent": sent, "cancelled": cancelled, "failed": failed,
                "deferred_s": max(0, round(self.hold_until - time.time())),
                "pending": self.conn.execute("SELECT COUNT(*) FROM slack_outbox WHERE state IN ('pending','unknown',"
                                             "'sending')").fetchone()[0]}

    def _set(self, item, state: str, ts: str | None = None, unknown_at: float | None = None) -> None:
        with store.tx(self.conn):
            self.conn.execute("UPDATE slack_outbox SET state=?, slack_ts=COALESCE(?, slack_ts), attempts=attempts+1,"
                              " unknown_at=COALESCE(?, unknown_at), updated_at=? WHERE item_key=?",
                              (state, ts, unknown_at, store.now(), item["item_key"]))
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


def _confirm(conn, q, item) -> list[dict] | None:
    """A proposal's one button: the option Neon read, on the option set the person saw."""
    offer = neon_chat.proposal(conn, item["item_key"])
    if q is None or offer is None or q["state"] not in ("open", "held") or q["option_version"] != item["option_version"]:
        return None  # decided meanwhile, or the options moved on: the text alone (it decides nothing)
    label = next((o["label"] for o in json.loads(q["options"]) if o["id"] == offer["choice"]), None)
    return [{"id": offer["choice"], "label": "이 선택으로 확정",
             "value": f"{q['run_id']}|{q['question_id']}|{item['option_version']}|{offer['choice']}"}] if label else None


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
        """Redacts the whole record, the traceback included: the handler would otherwise format
        `exc_info`/`stack_info` itself, after this filter, unredacted."""
        def filter(self, record):
            text = record.getMessage()
            if record.exc_info:
                text += "\n" + logging.Formatter().formatException(record.exc_info)
            elif record.exc_text:
                text += "\n" + record.exc_text
            if record.stack_info:
                text += "\n" + record.stack_info
            record.msg, record.args = redact(text), ()
            record.exc_info = record.exc_text = record.stack_info = None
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


def check_dm(transport: SlackTransport, ident: dict) -> None:
    """`dm_channel` must be the DM between the bot and the approver (`conversations.info`, scope im:read)."""
    try:
        ch = transport._call(False, transport.web.conversations_info, channel=ident["dm_channel"]).get("channel") or {}
    except Disconnected:
        raise MaestroError("could not check the Slack dm_channel (connection or rate limit)",
                           code="slack_connect_failed") from None
    if ch.get("is_im") is not True or ch.get("user") != ident["approver_id"]:
        raise MaestroError("Slack approver config: dm_channel is not the direct message with approver_id",
                           code="slack_config_invalid")


def serve(root: Path, conn, web, sm, response_cls, seconds: float | None = None, once: bool = False,
          emit=None, pilot: bool = True, stop_when=None) -> int:
    """Socket Mode in -> durable inbox (ACK after persisting) -> process -> autopilot (checkpoint questions,
    a drive per run with a due continuation) -> sync -> report tick -> flush.
    A new Socket Mode session (startup or reconnect) re-asks open questions: replies may have been missed.
    Returns 0; with `once`, 1 when outbox work is left (pending/unknown, or deferred by a rate limit)."""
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
    flushed = {"pending": 0, "deferred_s": 0}
    neon = None
    lock = _serve_lock(root)
    try:
        b = Bridge(root, conn, SlackTransport(web))
        neon = neon_chat.Worker(root) if b.voice else None
        if not b.voice:
            neon_chat.retire(conn)  # left by an earlier serve with voice on: answered in the runtime's words
        check_dm(b.t, b.id)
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
            piloted = autopilot.tick(root, conn) if pilot else {"checkpoints": [], "drives": []}
            synced = b.sync()
            reports = []
            if last_tick is None or time.monotonic() - last_tick >= TICK_EVERY_S:
                last_tick = time.monotonic()
                for (run_id,) in conn.execute("SELECT run_id FROM runs WHERE state != 'cancelled' ORDER BY created_at"
                                              ).fetchall():  # no open read cursor while tick writes
                    if (r := reporting.tick(root, conn, run_id)) is not None:
                        reports.append(f"{run_id}:{r['report_key']}")
            late = []

            def between():  # a slow flush must not hold ACKs back (Slack's ~3 s) or outlive a stop signal
                late.append(_drain(inbox, sm, b, response_cls, emit, 0))
                return bool(stop)
            flushed = b.flush(between)
            received += sum(late)
            if neon is not None and conn.execute("SELECT 1 FROM slack_voice WHERE state='pending' UNION ALL"
                                                 " SELECT 1 FROM slack_turns WHERE state='pending' LIMIT 1").fetchone():
                neon.kick()  # Neon writes on its own thread; the next passes post what it finished
            for f in flushed["failed"]:
                emit(status="failed", **f)
            if received or processed or synced or reports or piloted["drives"] or piloted["checkpoints"] \
                    or any(flushed[k] for k in ("sent", "cancelled", "failed")):
                emit(status="tick", received=received, outcomes=[r.get("outcome") for r in processed],
                     queued=synced, reports=reports, connected=sm.is_connected(), **piloted, **flushed)
            if once or stop or (end is not None and time.monotonic() >= end) or (stop_when and stop_when()):
                break
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
        sm.close()
        if neon is not None:
            neon.close()  # finishes the item in hand (one Neon call at most), starts no other
            if once and not stop:  # one full pass: what Neon wrote meanwhile is posted now, not left owed
                neon_chat.work(root, conn, lambda: bool(stop))
                b.flush(lambda: bool(stop))
        lock.close()
    flushed["pending"] = conn.execute(  # counted after the worker stopped: anything still owed to the person
        "SELECT (SELECT COUNT(*) FROM slack_outbox WHERE state IN ('pending','unknown','sending'))"
        " + (SELECT COUNT(*) FROM slack_inbox WHERE state='received')"
        " + (SELECT COUNT(*) FROM slack_voice WHERE state='pending')"
        " + (SELECT COUNT(*) FROM slack_turns WHERE state='pending')").fetchone()[0]
    left = once and bool(flushed["pending"] or flushed["deferred_s"])
    emit(ok=not left, status="stopped", reason="signal" if stop else "once" if once else
         "seconds" if end is not None and time.monotonic() >= end else "condition",
         pending=flushed["pending"], deferred_s=flushed["deferred_s"])
    return 1 if left else 0


def _serve_lock(root: Path):
    """One `serve` per project (an OS lock, released when the process ends): two would answer the same
    messages and post the same items."""
    import fcntl
    f = open(root / ".maestro" / "slack-serve.lock", "a")  # noqa: SIM115  held for the serve's life
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise MaestroError("another `maestro slack serve` is running for this project",
                           code="slack_serve_running") from None
    return f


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
