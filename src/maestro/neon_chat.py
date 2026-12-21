"""Slack as a conversation with Neon (ADR-0020). Opt-in: `[slack] voice = "human_interface"`.

Outbound: every runtime notice (question, answer received, work resumed, done, ...) is rewritten by Neon
as a short Korean chat message before it is posted. Inbound: any DM text that is not a button or an
exact option reply goes to Neon, which answers from the run records and may read the text as an answer
to an open question. Neon only proposes `{question_id, choice | answer, confident}`; the runtime applies
it through `questions.apply_answer` (the same checks and audit trail as a button), and only when Neon is
confident. Every number, id or SHA in Neon's text must appear in its inputs, else the runtime's own text
is sent. Neon calls take 10-30 s, so `serve` runs them on a worker thread (`Worker`): ACKs never wait.
"""

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import MaestroError, questions, reporting, reviews, specialists, store

ROLE = "human_interface"  # Neon
VOICE, CHAT = "slack_voice", "slack_chat"
METHODS = (VOICE, CHAT)
VOICED_KINDS = ("question", "ack", "resumed", "report", "held", "stale", "reask", "clarify", "confirm")
WAIT_S = 120          # an item waits at most this long for its voice, then goes out as the runtime wrote it
DEFAULT_CAP = 60      # Neon calls per run for Slack (`[slack] max_neon_calls_per_run`), apart from work calls
HISTORY = 12
VOICE_SCHEMA = specialists.SCHEMAS / "slack-voice-v1.schema.json"
CHAT_SCHEMA = specialists.SCHEMAS / "slack-chat-v1.schema.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_voice (
  item_key TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK (state IN ('pending','done','failed')),
  text TEXT,
  detail TEXT,
  since REAL NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slack_turns (
  turn_key TEXT PRIMARY KEY,
  run_id TEXT,                        -- pinned when the message arrives, never moved to another run
  question_id TEXT,                   -- set for a reply in a decision's thread
  text TEXT NOT NULL,
  evidence TEXT NOT NULL,
  inbox_id INTEGER,                   -- receipt order (slack_inbox.id)
  answers_seen INTEGER NOT NULL,      -- last question_answers.id when it arrived
  state TEXT NOT NULL CHECK (state IN ('pending','working','done','failed')),
  claimed_by TEXT,
  claimed_at REAL,
  neon TEXT,                          -- Neon's checked reading, kept while the turn waits (no second call)
  result TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def enabled(root: Path) -> bool:
    v = reviews.config(root).get("slack", {}).get("voice")
    if v not in (None, ROLE):
        raise MaestroError(f"[slack] voice must be {ROLE!r} (Neon) or unset", code="invalid_config")
    return v == ROLE


def cap(root: Path) -> int:
    c = reviews.config(root).get("slack", {}).get("max_neon_calls_per_run", DEFAULT_CAP)
    if isinstance(c, bool) or not isinstance(c, int) or c < 0:
        raise MaestroError("[slack] max_neon_calls_per_run must be a non-negative integer", code="invalid_config")
    return c


# --- facts ---------------------------------------------------------------------------------------

_TOKEN = re.compile(r"(?<![0-9A-Za-z])[-+.]?[0-9A-Za-z][0-9A-Za-z._:/+-]*")  # -3 and .3 are not 3
# runtime ids mean nothing to the person (r-9b4a…, Q-1, T-1, F-01, lead-T-1-…): Neon names things instead
_INTERNAL_ID = re.compile(r"(?<![A-Za-z0-9-])(?:(?:[A-Za-z]{1,3}|lead|job)-(?=[0-9A-Za-z-]*[0-9])[0-9A-Za-z][0-9A-Za-z-]*"
                          r"|[A-Za-z]{1,3}-[0-9a-f]{8,}(?![0-9A-Za-z]))")  # also hex ids without a digit
_HEX = re.compile(r"[0-9a-f]+")


def _facts(s: str) -> set[str]:
    """Tokens that carry a digit (numbers, ids, SHAs, versions), as written."""
    return {t.rstrip("._:/+-") for t in _TOKEN.findall(unicodedata.normalize("NFKC", s)) if any(c.isdigit() for c in t)}


def problems(text: str, sources: str) -> list[str]:
    """Why Neon's text may not be sent: an internal id (run, question, task, finding ...), a number/SHA its
    inputs do not contain (a SHA may be shortened to 7+ characters), a link or local path, or a length
    Slack would cut."""
    norm = unicodedata.normalize("NFKC", text)
    out = [f"internal id: {i!r}" for i in dict.fromkeys(_INTERNAL_ID.findall(norm))]
    if m := (specialists.LOCAL_PATH.search(norm) or re.search(r"\S*://", norm)):
        out.append(f"link or local path: {norm[m.start():m.start() + 60]!r}")
    known = _facts(sources)
    for t in sorted(_facts(_INTERNAL_ID.sub(" ", norm))):
        if t not in known and not (len(t) >= 7 and _HEX.fullmatch(t) and any(  # a SHA shortened, nothing else
                len(k) >= 40 and _HEX.fullmatch(k) and k.startswith(t) for k in known)):
            out.append(f"not in the inputs: {t!r}")
    if any(not c.isascii() and unicodedata.category(c) in ("Nd", "Nl", "No") for c in norm):
        out.append("a number written in another script")
    if not norm.strip() or len(norm) > 3000:
        out.append("empty or longer than 3000 characters")
    return out


# --- inputs --------------------------------------------------------------------------------------

def _run_for(conn, run_id: str | None):
    """The run a Neon call is recorded under: the given one, else the newest active run, else the newest."""
    if run_id:
        r = store.get_run(conn, run_id)
        return r if r is not None and r["plan_version"] is not None else None
    row = conn.execute("SELECT run_id FROM runs WHERE plan_version IS NOT NULL AND state != 'cancelled'"
                       " ORDER BY state = 'done', updated_at DESC, rowid DESC LIMIT 1").fetchone()
    return store.get_run(conn, row[0]) if row else None


def _question(q) -> dict:
    v = questions.view(q)
    cls = v["classification"] or {}
    return {"run_id": q["run_id"], "question_id": v["question_id"], "state": v["state"], "issue": v["issue"],
            "option_version": v["option_version"],
            "text": v["text"], "options": [{"id": o["id"], "label": o["label"]} for o in v["options"] or []],
            "recommendation": cls.get("recommendation"), "reason": cls.get("reason"),
            "waiting_tasks": [b["task_id"] for b in v["blocks"] or []]}


def _open_questions(conn, run_id: str | None = None) -> list[dict]:
    return [_question(q) for q in conn.execute(
        "SELECT * FROM questions WHERE state IN ('open','held') AND route IN ('human','unclassified')"
        " AND (? IS NULL OR run_id=?) ORDER BY created_at", (run_id, run_id)).fetchall()]


def _run_info(root: Path, conn, run_id: str) -> dict:
    run = store.get_run(conn, run_id)
    plan = reviews.plan_of(conn, root, run) if run["plan_version"] is not None else {}
    out = {"topic": run["topic"], "summary": reporting.summary(root, conn, run_id),
           "task_names": {t["task_id"]: t.get("deliverable") for t in plan.get("tasks", [])},
           "question_names": {q["question_id"]: q["text"] for q in conn.execute(
               "SELECT question_id, text FROM questions WHERE run_id=? ORDER BY n", (run_id,))}}
    result = reviews._run_dir(root, run_id) / "result.md"
    if result.is_file():
        out["result_md"] = result.read_text("utf-8")[:6000]
    return out


def _history(conn, run_id: str) -> list[dict]:
    """The last messages about this run only (another run's talk never goes into its calls)."""
    bot = conn.execute("SELECT o.updated_at t, COALESCE(v.text, o.text) text FROM slack_outbox o LEFT JOIN slack_voice v"
                       " ON v.item_key = o.item_key AND v.state = 'done' WHERE o.state = 'sent' AND o.run_id = ?"
                       " ORDER BY o.updated_at DESC LIMIT ?", (run_id, HISTORY)).fetchall()
    user = conn.execute("SELECT created_at t, text FROM slack_turns WHERE run_id = ? ORDER BY created_at DESC LIMIT ?",
                        (run_id, HISTORY)).fetchall()
    rows = sorted([("neon", r["t"], r["text"]) for r in bot] + [("user", r["t"], r["text"]) for r in user],
                  key=lambda x: x[1])[-HISTORY:]
    return [{"from": who, "text": text[:1500]} for who, _, text in rows]


def _files(docs: dict) -> dict[str, str]:
    return {k: json.dumps(specialists.redact_deep(v), ensure_ascii=False, indent=1, default=str) for k, v in docs.items()}


def _job(prefix: str, key: str) -> str:
    return f"{prefix}-{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def _ask(root: Path, conn, run, method: str, key: str, files: dict, schema: Path, default: dict, field: str,
         stop=lambda: False):
    """Neon's text for `field`, with one retry that names what was wrong (none once `stop()`).
    Returns (text or None, result, detail)."""
    prompt, tries = specialists.PROMPTS[method], []
    for n in (1, 2):
        if n == 2 and stop():
            break
        res, attempts = specialists.call(root, conn, run, ROLE, method, _job(method, f"{key}#{n}"), files, schema,
                                         prompt, default=default)
        if res is None or not res.ok:
            tries.append({"attempts": attempts, "failure": res.failure if res is not None else "refused"})
            return None, None, {"tries": tries}
        text = (res.payload.get(field) or "").strip()
        bad = problems(text, "\n".join(files.values()))
        tries.append({"attempt_id": res.attempt_id, **({"rejected": bad, "draft": text[:3000]} if bad else {})})
        if not bad:
            return text, res, {"tries": tries}
        prompt = (specialists.PROMPTS[method] + "\nYour previous text was rejected: " + "; ".join(bad)
                  + ". Write it again without them: name tasks, questions and options by what they are.")
    return None, None, {"tries": tries}


# --- outbound: voice -----------------------------------------------------------------------------

def awaiting(conn, item) -> str | None:
    """Inside flush's claim transaction: the text to post, or None while Neon is still writing it. The first
    look registers the item for the worker; after WAIT_S the runtime's own text goes out."""
    if item["kind"] not in VOICED_KINDS:
        return item["text"]
    row = conn.execute("SELECT * FROM slack_voice WHERE item_key=?", (item["item_key"],)).fetchone()
    if row is None and item["state"] == "pending":
        conn.execute("INSERT INTO slack_voice VALUES (?, 'pending', NULL, NULL, ?, ?)",
                     (item["item_key"], time.time(), store.now()))
        return None
    if row is not None and row["state"] == "pending":
        if time.time() - row["since"] < WAIT_S:
            return None
        conn.execute("UPDATE slack_voice SET state='failed', detail=?, updated_at=? WHERE item_key=?",
                     (json.dumps({"failure": f"no voice within {WAIT_S} s"}), store.now(), item["item_key"]))
        return item["text"]
    return row["text"] if row is not None and row["state"] == "done" else item["text"]


def _settle_voice(conn, key: str, text: str | None, detail: dict) -> None:
    with store.tx(conn):
        conn.execute("UPDATE slack_voice SET state=?, text=?, detail=?, updated_at=? WHERE item_key=? AND state='pending'",
                     ("done" if text else "failed", text, json.dumps(detail, ensure_ascii=False, default=str),
                      store.now(), key))


def voice(root: Path, conn, key: str, stop=lambda: False) -> str | None:
    """Neon writes the chat text of outbox item `key`; returns it, or None (the runtime's text is used)."""
    item = conn.execute("SELECT * FROM slack_outbox WHERE item_key=?", (key,)).fetchone()
    run = _run_for(conn, item["run_id"]) if item is not None else None
    if run is None:
        _settle_voice(conn, key, None, {"failure": "no run with a plan to record the call under"})
        return None
    docs = {"message.json": {"kind": item["kind"], "text": item["text"]},
            "run.json": _run_info(root, conn, run["run_id"])}
    if item["question_id"] and (q := questions._q(conn, item["run_id"], item["question_id"])) is not None:
        docs["question.json"] = _question(q)
    text, _, detail = _ask(root, conn, run, VOICE, key, _files(docs), VOICE_SCHEMA, {"text": item["text"]}, "text",
                           stop)
    _settle_voice(conn, key, text, detail)
    return text


# --- inbound: conversation -----------------------------------------------------------------------

def pick_run(conn) -> str | None:
    """The run a top-level message is about: the only run with open decisions, else the newest active run."""
    asking = {q["run_id"] for q in _open_questions(conn)}
    run = _run_for(conn, next(iter(asking)) if len(asking) == 1 else None)
    return run["run_id"] if run is not None else None


def take(conn, key: str, text: str, evidence: dict, run_id: str | None, question_id: str | None = None) -> dict:
    """Inside Bridge.process: a DM text for Neon. Its run is fixed now (the thread's run, else `pick_run`),
    with its receipt order, so later events can never move it to another run or reorder it."""
    with store.tx(conn):
        inbox = conn.execute("SELECT id FROM slack_inbox WHERE dedup_key=?", (key,)).fetchone()
        seen = conn.execute("SELECT COALESCE(MAX(id), 0) FROM question_answers").fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO slack_turns (turn_key, run_id, question_id, text, evidence, inbox_id,"
                     " answers_seen, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?, 'pending', ?, ?)",
                     (key, run_id, question_id, text, json.dumps(evidence, ensure_ascii=False),
                      inbox[0] if inbox else None, seen, store.now(), store.now()))
    return {"outcome": "neon", **({"question_id": question_id} if question_id else {})}


LEASE_S = 600  # a claimed turn whose worker died is taken over after this


def _claim(conn, key: str, me: str) -> bool:
    with store.tx(conn):
        return conn.execute(
            "UPDATE slack_turns SET state='working', claimed_by=?, claimed_at=?, updated_at=? WHERE turn_key=? AND"
            " (state='pending' OR (state='working' AND claimed_at<?))",
            (me, time.time(), store.now(), key, time.time() - LEASE_S)).rowcount == 1


def _end_turn(c, key: str, me: str, result: dict, item: tuple | None) -> bool:
    """Inside a transaction: end the turn if this worker still holds it, then queue its message (once)."""
    from .slack_bridge import enqueue
    if not c.execute("UPDATE slack_turns SET state=?, result=?, updated_at=? WHERE turn_key=? AND state='working'"
                     " AND claimed_by=?", ("done" if item is not None else "failed",
                                           json.dumps(result, ensure_ascii=False, default=str), store.now(), key,
                                           me)).rowcount:
        return False
    if item is not None:
        enqueue(c, *item)
    return True


def _finish_turn(conn, key: str, me: str, result: dict, item: tuple | None) -> dict:
    with store.tx(conn):
        _end_turn(conn, key, me, result, item)
    return result


SORRY = "지금은 답을 만들지 못했습니다. 잠시 뒤 다시 말씀해 주세요."
NOT_APPLIED = "말씀하신 내용을 결정으로 반영하지 못했어요. 버튼으로 고르시거나, 선택지 가운데 하나를 골라 다시 말씀해 주세요."


class _Later(Exception):
    """A newer Slack event is not processed yet: decide nothing now (it may be a hold)."""


class _Lost(Exception):
    """Another worker took this turn over."""


def chat(root: Path, conn, key: str, stop=lambda: False, me: str | None = None) -> dict:
    """Neon answers one DM text; a confident reading as an answer is applied by the runtime.
    The turn's pinned run is the only run Neon hears about; a thread reply decides its own question only."""
    from .slack_bridge import NO_RUN_TEXT, question_key
    me = me or f"{os.getpid()}:{threading.get_ident()}"
    if not _claim(conn, key, me):
        return {"outcome": "settled"}
    turn = conn.execute("SELECT * FROM slack_turns WHERE turn_key=?", (key,)).fetchone()
    ev, thread_q = json.loads(turn["evidence"]), turn["question_id"]
    run = _run_for(conn, turn["run_id"]) if turn["run_id"] else None
    if run is None:
        return _finish_turn(conn, key, me, {"outcome": "no_run"}, (f"chat:{key}", None, None, "chat", NO_RUN_TEXT))
    run_id = run["run_id"]
    cands = [q for q in _open_questions(conn, run_id) if thread_q is None or q["question_id"] == thread_q]
    if turn["neon"]:  # read before, then held back by a newer event: no second call
        cached = json.loads(turn["neon"])
        reply, payload, attempt, info = cached["reply"], cached["payload"], cached["attempt_id"], cached["info"]
    else:
        files = _files({"message.json": {"text": turn["text"], "thread_question": thread_q}, "questions.json": cands,
                        "history.json": _history(conn, run_id), "run.json": _run_info(root, conn, run_id)})
        reply, res, info = _ask(root, conn, run, CHAT, key, files, CHAT_SCHEMA, {"reply": "", "intent": None},
                                "reply", stop)
        if reply is None:
            return _finish_turn(conn, key, me, {**info, "outcome": "neon_failed"},
                                (f"chat:{key}", run_id, thread_q, "chat", SORRY))
        payload, attempt = res.payload, res.attempt_id
    intent = payload.get("intent") or {}
    target = next((q for q in cands if (q["run_id"], q["question_id"]) == (intent.get("run_id"), intent.get("question_id"))),
                  None)
    answer = None
    if target is not None:  # always against the option set the person saw: a set that moved on is stale
        version = ev.get("option_version", target["option_version"])
        if target["options"] and intent.get("choice"):
            answer = {"choice": intent["choice"], "option_version": version}
        elif not target["options"] and (intent.get("answer") or "").strip():
            answer = {"answer": intent["answer"].strip(), "option_version": version}
    if intent.get("confident") is not True:
        return _finish_turn(conn, key, me, {**info, "outcome": "chat", "intent": intent or None},
                            (f"chat:{key}", run_id, thread_q, "chat", reply))
    if answer is None:  # Neon was sure, but of nothing the runtime can apply: never let its reply say otherwise
        return _finish_turn(conn, key, me, {**info, "outcome": "not_applicable", "intent": intent, "draft": reply},
                            (f"chat:{key}", run_id, thread_q, "chat", NOT_APPLIED))
    qid = target["question_id"]
    qk = question_key(conn, run_id, qid)
    evidence = {**ev, "verbatim": turn["text"], "interpreted_by": {"role": ROLE, "attempt_id": attempt, "intent": intent}}
    done = {**info, "intent": intent}

    def within(c, result):  # the reply and the turn's end commit with the decision, or nothing does
        if turn["inbox_id"] is not None and c.execute("SELECT 1 FROM slack_inbox WHERE state='received' AND id>?",
                                                      (turn["inbox_id"],)).fetchone():
            raise _Later()
        o = result["outcome"]
        if o == "applied":
            item = (f"{qk}:ack", run_id, qid, "chat", reply)
        elif o == "held":
            item = (f"{qk}:held:{key}", run_id, qid, "chat", reply)
        else:
            item = (f"{qk}:stale:{key}", run_id, qid, "stale", f"{qid}: 적용하지 않았습니다 ({result.get('reason') or o})")
        done["outcome"] = f"answer_{o}"
        if not _end_turn(c, key, me, done, item):
            raise _Lost()
    try:
        questions.apply_answer(root, conn, run_id, qid, answer, source="slack", answer_key=f"slack:{key}",
                               evidence=evidence, after_answer=turn["answers_seen"], within=within)
    except _Later:
        with store.tx(conn):  # back to pending with Neon's reading kept; the next pass decides after that event
            conn.execute("UPDATE slack_turns SET state='pending', claimed_by=NULL, neon=?, updated_at=? WHERE"
                         " turn_key=? AND claimed_by=?", (json.dumps({"reply": reply, "payload": payload,
                                                                       "attempt_id": attempt, "info": info},
                                                                      ensure_ascii=False, default=str),
                                                           store.now(), key, me))
        return {"outcome": "later"}
    except _Lost:
        return {"outcome": "lost"}
    except MaestroError as e:  # before the commit: refuse; after it (resume trouble): the turn is already done
        return _finish_turn(conn, key, me, {**done, "outcome": "answer_invalid", "reason": e.code},
                            (f"{qk}:stale:{key}", run_id, qid, "stale", f"{qid}: 적용하지 않았습니다 ({e.code})"))
    return done


# --- worker --------------------------------------------------------------------------------------

def work(root: Path, conn, stop=lambda: False) -> dict:
    """Every pending voice and conversation turn, in order (tests and `serve`'s worker thread); `stop()` is
    checked before each item, so a stopping `serve` never starts another call."""
    done = {"voiced": 0, "chats": 0, "errors": []}
    for (key,) in conn.execute("SELECT item_key FROM slack_voice WHERE state='pending' ORDER BY since").fetchall():
        if stop():
            return done
        try:
            voice(root, conn, key, stop)
            done["voiced"] += 1
        except Exception as e:  # noqa: BLE001  a failed voice only means the runtime's own text is posted
            _settle_voice(conn, key, None, {"failure": f"{type(e).__name__}: {getattr(e, 'code', '')}"})
            done["errors"].append(key)
    for turn in conn.execute("SELECT * FROM slack_turns WHERE state='pending' OR (state='working' AND claimed_at<?)"
                             " ORDER BY inbox_id, created_at", (time.time() - LEASE_S,)).fetchall():
        if stop():
            return done
        me = f"{os.getpid()}:{threading.get_ident()}"
        try:
            if chat(root, conn, turn["turn_key"], stop, me)["outcome"] not in ("settled", "later", "lost"):
                done["chats"] += 1
        except Exception as e:  # noqa: BLE001  the person still hears back
            _finish_turn(conn, turn["turn_key"], me, {"outcome": "error", "failure": f"{type(e).__name__}"},
                         (f"chat:{turn['turn_key']}", turn["run_id"], turn["question_id"], "chat", SORRY))
            done["errors"].append(turn["turn_key"])
    return done


class Worker:
    """One background thread with its own connection: Neon calls never hold up `serve`'s ACKs."""

    def __init__(self, root: Path):
        self.root, self.pool, self.busy = root, ThreadPoolExecutor(max_workers=1, thread_name_prefix="neon"), None
        self.stopping = False

    def kick(self) -> None:
        if not self.stopping and (self.busy is None or self.busy.done()):
            self.busy = self.pool.submit(self._run)

    def _run(self) -> dict:
        conn = store.connect(self.root / ".maestro")
        try:
            return work(self.root, conn, lambda: self.stopping)
        finally:
            conn.close()

    def close(self) -> None:
        """Let the item in hand finish (it applies nothing half-way) and start no other; the rest stays
        pending for the next `serve`."""
        self.stopping = True
        self.pool.shutdown(wait=True, cancel_futures=True)
