"""Slack as a conversation with Neon (ADR-0020). Opt-in: `[slack] voice = "human_interface"`.

Outbound: every runtime notice (question, answer received, work resumed, done, ...) is rewritten by Neon
as a short Korean chat message before it is posted. Inbound: any DM text that is not a button or an
exact option reply goes to Neon, which answers from the run records and may read the text as choosing an
option of an open decision. Neon never decides: a confident reading is posted with one confirm button,
and only the person's click decides (the ordinary button path, bound to the question and option set). Every number, id or SHA in Neon's text must appear in its inputs, else the runtime's own text
is sent. Neon calls take 10-30 s, so `serve` runs them on a worker thread (`Worker`): ACKs never wait.
"""

import hashlib
import json
import re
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
  run_id TEXT,                        -- as of receipt, never moved to another run
  question_id TEXT,                   -- set for a reply in a decision's thread
  text TEXT NOT NULL,
  evidence TEXT NOT NULL,
  inbox_id INTEGER NOT NULL,          -- receipt order (slack_inbox.id)
  context TEXT NOT NULL,              -- as of receipt: {open: {question_id: option_version}, several}
  state TEXT NOT NULL CHECK (state IN ('pending','done','failed')),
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

_TOKEN = re.compile(r"(?<![0-9A-Za-z])[-+]?\.?[0-9A-Za-z](?:[0-9A-Za-z._:/+-]|,(?=[0-9]))*")  # -3, .3, 1,500
_SHA_WORD = re.compile(r"[0-9a-fA-F]{7,40}")  # a SHA may have no digit (deadbeef, DEADBEEF)
_DASHES = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d"})


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).translate(_DASHES)
# runtime ids mean nothing to the person (r-9b4a…, Q-1, T-1, F-01, lead-T-1-…): Neon names things instead
_DASHED = (r"(?:[A-Za-z]{1,3}|lead|job)-(?=[0-9A-Za-z-]*[0-9])[0-9A-Za-z][0-9A-Za-z-]*"
           r"|[A-Za-z]{1,3}-[0-9a-f]{8,}(?![0-9A-Za-z])")  # r-…, Q-1, F-01; also hex ids without a digit
_INTERNAL_ID = re.compile(r"(?<![A-Za-z0-9-])(?:[A-Z]{1,2}[0-9]{1,4}(?![0-9A-Za-z])|" + _DASHED + ")")
_LINE_ID = re.compile(r"(?<![A-Za-z0-9-])(?:(?:[A-Za-z]{1,3}|lead|job)-[0-9a-f]{6,}|[A-Z]-[0-9]{1,3})(?![0-9A-Za-z-])")
# ^ the decision line's ids: run/lead/job hex ids and Q-1, T-1, F-01; never UTF-8 or SHA-256
_HEX = re.compile(r"[0-9a-f]+")


def _facts(s: str) -> set[str]:
    """Tokens that carry a digit (numbers, ids, SHAs, versions), as written."""
    out = set()
    for t in _TOKEN.findall(_norm(s)):
        t = t.rstrip("._:/+-")
        if any(c.isdigit() for c in t):
            out.add(t)
        out |= {p.lower() for p in re.split(r"[:/._+-]", t) if _SHA_WORD.fullmatch(p) and not p.isdigit()}
    return out


def _ids(files: dict) -> set[str]:
    """Internal ids named in the inputs: values of id fields, and the keys of the name maps."""
    out: set[str] = set()

    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("task_names", "question_names") and isinstance(v, dict):
                    out.update(str(i) for i in v)
                walk(v, k)
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, str) and (key == "id" or key.endswith("_id")) and 0 < len(x) <= 40:
            out.add(x)
    for doc in files.values():
        try:
            walk(json.loads(doc))
        except ValueError:
            pass
    return {i.lower() for i in out}


_RELATIVE = re.compile(r"(?<![\w/.])(?:\.{1,2}/[^\s)\]>`'\"]+|www\.[^\s)\]>`'\"]+)")


def problems(text: str, sources: str, ids: set[str] | frozenset = frozenset()) -> list[str]:
    """Why Neon's text may not be sent: an internal id (run, question, task, finding ...), a number/SHA its
    inputs do not contain (a SHA may be shortened to 7+ characters), a link or local path, or a length
    Slack would cut."""
    norm = _norm(text)
    out = [f"internal id: {i!r}" for i in dict.fromkeys(_INTERNAL_ID.findall(norm))]
    out += [f"internal id: {t!r}" for t in dict.fromkeys(w.strip("_-") for w in re.findall(r"[0-9A-Za-z][0-9A-Za-z_-]*", norm))
            if t.lower() in ids and f"internal id: {t!r}" not in out]  # also inside Slack's _italics_
    if m := (specialists.LOCAL_PATH.search(norm) or re.search(r"\S*://", norm) or _RELATIVE.search(norm)):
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
                                         prompt, default=default, stop=stop)
        if res is None or not res.ok:
            tries.append({"attempts": attempts, "failure": res.failure if res is not None else "refused"})
            return None, None, {"tries": tries}
        text = (res.payload.get(field) or "").strip()
        bad = problems(text, "\n".join(files.values()), _ids(files))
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


def receipt(conn) -> dict:
    """Inside Bridge.receive's transaction: what a message is read against, fixed when it arrives. `shown`:
    every open decision posted to Slack, with the option set and Slack ts of its last post."""
    shown = []
    for q in _open_questions(conn):
        post = conn.execute("SELECT option_version, slack_ts FROM slack_outbox WHERE kind='question' AND"
                            " state='sent' AND run_id=? AND question_id=? ORDER BY updated_at DESC, rowid DESC"
                            " LIMIT 1", (q["run_id"], q["question_id"])).fetchone()
        if post is not None:
            shown.append([q["run_id"], q["question_id"], post["option_version"], post["slack_ts"]])
    return {"run": shown[0][0] if len(shown) == 1 else pick_run(conn), "shown": shown}


def _before(post_ts, msg_ts) -> bool:
    try:
        return float(post_ts) < float(msg_ts)
    except (TypeError, ValueError):
        return False


def take(conn, key: str, text: str, evidence: dict, run_id: str | None = None, question_id: str | None = None,
         option_version: int | None = None) -> dict:
    """Inside Bridge.process: a DM text for Neon, read against what was true when it arrived. A reply in a
    decision's thread decides that decision only. Anything else decides only when exactly one decision was
    shown in Slack then, posted before the message (its options are the ones the person saw); with several,
    it decides nothing and the person is asked to answer in the decision's thread."""
    inbox = conn.execute("SELECT id, context FROM slack_inbox WHERE dedup_key=?", (key,)).fetchone()
    ctx = json.loads(inbox["context"] or "{}")
    shown = ctx.get("shown") or []
    run_id = run_id or ctx.get("run")
    if question_id:
        snap = {question_id: option_version}
    elif len(shown) == 1 and shown[0][0] == run_id and _before(shown[0][3], evidence.get("ts")):
        snap = {shown[0][1]: shown[0][2]}
    else:
        snap = {}
    with store.tx(conn):
        conn.execute("INSERT OR IGNORE INTO slack_turns (turn_key, run_id, question_id, text, evidence, inbox_id,"
                     " context, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?, 'pending', ?, ?)",
                     (key, run_id, question_id, text, json.dumps(evidence, ensure_ascii=False), inbox["id"],
                      json.dumps({"open": snap, "several": not question_id and len(shown) > 1}),
                      store.now(), store.now()))
    return {"outcome": "neon", **({"question_id": question_id} if question_id else {})}


def _end_turn(c, key: str, result: dict, item: tuple | None, here: bool = True, **kw) -> bool:
    """Inside a transaction: end a pending turn and queue its message, once (`here`: in the person's thread;
    otherwise in its question's)."""
    from .slack_bridge import enqueue
    if not c.execute("UPDATE slack_turns SET state=?, result=?, updated_at=? WHERE turn_key=? AND state='pending'",
                     ("done" if item is not None else "failed", json.dumps(result, ensure_ascii=False, default=str),
                      store.now(), key)).rowcount:
        return False
    if item is not None:  # in the thread the person wrote in, even if the question was posted again since
        ev = json.loads(c.execute("SELECT evidence FROM slack_turns WHERE turn_key=?", (key,)).fetchone()[0])
        enqueue(c, *item, thread_ts=ev.get("thread_ts") if here else None, **kw)
    return True


def _finish_turn(conn, key: str, result: dict, item: tuple | None, **kw) -> dict:
    with store.tx(conn):
        _end_turn(conn, key, result, item, **kw)
    return result


SORRY = "지금은 답을 만들지 못했습니다. 잠시 뒤 다시 말씀해 주세요."
NOT_APPLIED = "말씀하신 내용을 선택지 가운데 하나로 정하지 못했어요. 버튼으로 고르시거나, 선택지를 골라 다시 말씀해 주세요."
SEVERAL = "기다리는 결정이 여러 개라 어느 것에 대한 말씀인지 정할 수 없어요. 해당 질문 메시지의 스레드에서 답해 주세요."
FREE_TEXT = "이 결정은 선택지가 없어요. 질문 메시지의 스레드에 답을 적어 주시면, 그 말씀으로 확정할지 묻는 버튼을 보내 드려요."
ANSWER_MAX = 500  # a free answer is shown whole above its button; longer ones are typed in the terminal


ELSEWHERE = "이 말씀에 대한 답은 해당 질문 메시지의 스레드에 올렸어요."
CONFIRM_HINT = "확정하시려면 아래 버튼을 눌러 주세요."
EXPIRED = "그사이 이 결정이 이미 정해졌거나 선택지가 바뀌어서, 확정 버튼은 붙이지 않았어요."


def effect_word(option: dict) -> str:
    """What choosing the option does, in words: two options with the same label never look the same."""
    if option.get("hold"):
        return "보류"
    names = {"extra_review_rounds": "리뷰 한 번 더", "extra_real_calls": "실제 호출 추가", "findings": "리뷰 지적 처리",
             "fix_task": "작업 수정", "approve_compute": "장시간 검사 승인"}
    if option.get("effect"):
        return "진행: " + ", ".join(names.get(k, "작업 계속") for k in option["effect"])
    return "진행: 실패한 검사 다시 실행" if option.get("template") == "retry" else "답변으로 기록하고 진행"


def proposal_text(reply: str, question: str, option: dict, others: list[str], ids=frozenset()) -> str:
    """The runtime's own lines first (the option, what it does, the decision), so Slack's 3000-character cut
    can only shorten Neon's words or the decision's text, never the option the button confirms. Neon's words
    stay only if they name this option and no other: never a reply that says something else than the click does.
    Ids are taken out of the decision line: dashed ones (r-…, F-01) and those its inputs name, not words like S3."""
    head = f"선택: {option['label']} → {effect_word(option)}\n{CONFIRM_HINT}"
    if option["label"] not in reply or any(o in reply for o in others if o not in option["label"]):
        reply = ""
    question = _LINE_ID.sub("", (question.strip().splitlines() or [""])[0])
    question = re.sub(r"[0-9A-Za-z][0-9A-Za-z_-]*",
                      lambda m: "" if len(m[0]) > 1 and m[0].lower() in ids else m[0], question)
    question = re.sub(r"\[\s*\]|\s{2,}", " ", question).strip()
    room = 2900 - len(head)
    question = question if len(question) <= room // 2 else question[:room // 2 - 1] + "…"
    reply = reply if len(reply) <= room - len(question) else reply[:max(0, room - len(question) - 1)] + "…"
    return f"{head}\n결정: {question}" + (f"\n\n{reply}" if reply else "")


def proposal(conn, key: str) -> dict | None:
    """The option a `proposal:<turn>` post offers: {run_id, question_id, option_version, choice}."""
    row = conn.execute("SELECT result FROM slack_turns WHERE turn_key=?", (key.split(":", 1)[1],)).fetchone()
    return (json.loads(row[0]) or {}).get("proposal") if row and row[0] else None


def chat(root: Path, conn, key: str, stop=lambda: False) -> dict:
    """Neon answers one DM text. It never decides: when it confidently reads the text as choosing an option,
    the runtime posts that reading with one confirm button, and only the person's click (the ordinary button
    path: bound to the question and the option set shown) decides. Only the turn's run is shown to Neon."""
    from .slack_bridge import NO_RUN_TEXT
    turn = conn.execute("SELECT * FROM slack_turns WHERE turn_key=? AND state='pending'", (key,)).fetchone()
    if turn is None:
        return {"outcome": "settled"}
    thread_q, ctx = turn["question_id"], json.loads(turn["context"])
    run = _run_for(conn, turn["run_id"]) if turn["run_id"] else None
    if run is None:
        return _finish_turn(conn, key, {"outcome": "no_run"}, (f"chat:{key}", None, None, "chat", NO_RUN_TEXT))
    run_id, snap = run["run_id"], ctx["open"]
    cands = [q for q in _open_questions(conn, run_id) if q["question_id"] in snap]
    files = _files({"message.json": {"text": turn["text"], "thread_question": thread_q}, "questions.json": cands,
                    "history.json": _history(conn, run_id), "run.json": _run_info(root, conn, run_id)})
    reply, res, info = _ask(root, conn, run, CHAT, key, files, CHAT_SCHEMA, {"reply": "", "intent": None}, "reply",
                            stop)
    if reply is None:
        return _finish_turn(conn, key, {**info, "outcome": "neon_failed"},
                            (f"chat:{key}", run_id, thread_q, "chat", SORRY))
    intent = res.payload.get("intent") or {}
    if intent.get("confident") is not True:  # a conversation: Neon's answer as it is
        return _finish_turn(conn, key, {**info, "outcome": "chat", "intent": intent or None},
                            (f"chat:{key}", run_id, thread_q, "chat", reply))
    target = next((q for q in cands if (q["run_id"], q["question_id"]) == (intent.get("run_id"), intent.get("question_id"))),
                  None)
    option = next((o for o in (target or {}).get("options") or [] if o["id"] == intent.get("choice")), None)
    answer = turn["text"].strip()
    if option is None and target is not None and not target["options"] and intent.get("answer") \
            and 0 < len(answer) <= ANSWER_MAX:  # an option-less decision: the person's own words, on a click
        offer = {"run_id": run_id, "question_id": target["question_id"], "option_version": snap[target["question_id"]],
                 "choice": FREE, "answer": answer, "verbatim": turn["text"], "attempt_id": res.attempt_id}
        return _propose(conn, key, turn, {**info, "outcome": "proposed", "intent": intent, "proposal": offer},
                        proposal_text("", target["text"], {"label": answer}, [], _ids(files)))
    if option is None:  # Neon was sure, but of nothing that can be offered: never let its reply say otherwise
        text = SEVERAL if ctx.get("several") else FREE_TEXT if target is not None and not target["options"] \
            else NOT_APPLIED
        return _finish_turn(conn, key, {**info, "outcome": "not_applicable", "intent": intent, "draft": reply},
                            (f"chat:{key}", run_id, thread_q, "chat", text))
    offer = {"run_id": run_id, "question_id": target["question_id"], "option_version": snap[target["question_id"]],
             "choice": option["id"], "verbatim": turn["text"], "attempt_id": res.attempt_id}
    full = next(o for o in json.loads(questions._q(conn, run_id, target["question_id"])["options"])
                if o["id"] == option["id"])  # with its effect / hold: Neon's view leaves them out
    text = proposal_text(reply, target["text"], full, [o["label"] for o in target["options"] if o is not option],
                         _ids(files))
    return _propose(conn, key, turn, {**info, "outcome": "proposed", "intent": intent, "proposal": offer}, text)


FREE = "T"  # the button id of a free answer (option-less decisions have no option ids)


def _propose(conn, key: str, turn, result: dict, text: str) -> dict:
    offer = result["proposal"]
    with store.tx(conn):  # always under its question's post; a word where the person wrote, if elsewhere
        if _end_turn(conn, key, result, (f"proposal:{key}", offer["run_id"], offer["question_id"], "proposal", text),
                     here=False, option_version=offer["option_version"]) and turn["question_id"] != offer["question_id"]:
            from .slack_bridge import enqueue
            enqueue(conn, f"chat:{key}", offer["run_id"], turn["question_id"], "chat", ELSEWHERE,
                    thread_ts=json.loads(turn["evidence"]).get("thread_ts"))
    return result


VOICE_OFF = "지금은 대화로 답할 수 없어요. 결정은 버튼이나 선택지 문구로 답해 주세요."


def retire(conn) -> None:
    """`serve` without voice: what an earlier serve left for Neon is settled with the runtime's own text."""
    with store.tx(conn):
        conn.execute("UPDATE slack_voice SET state='failed', detail=?, updated_at=? WHERE state='pending'",
                     (json.dumps({"failure": "voice turned off"}), store.now()))
        conn.execute("DELETE FROM slack_turns WHERE state='pending' AND inbox_id IN"  # handled again: plainly,
                     " (SELECT id FROM slack_inbox WHERE state='received')")      # or by Neon if voice returns
        for t in conn.execute("SELECT turn_key, run_id, question_id FROM slack_turns WHERE state='pending'"
                              ).fetchall():
            _end_turn(conn, t["turn_key"], {"outcome": "voice_off"},
                      (f"chat:{t['turn_key']}", t["run_id"], t["question_id"], "chat", VOICE_OFF))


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
    for turn in conn.execute("SELECT * FROM slack_turns WHERE state='pending' ORDER BY inbox_id").fetchall():
        if stop():
            return done
        try:
            if chat(root, conn, turn["turn_key"], stop)["outcome"] != "settled":
                done["chats"] += 1
        except Exception as e:  # noqa: BLE001  the person still hears back
            _finish_turn(conn, turn["turn_key"], {"outcome": "error", "failure": f"{type(e).__name__}"},
                         (f"chat:{turn['turn_key']}", turn["run_id"], turn["question_id"], "chat", SORRY))
            done["errors"].append(turn["turn_key"])
    return done


class Worker:
    """One background thread with its own connection: Neon calls never hold up `serve`'s ACKs."""

    def __init__(self, root: Path, stop=lambda: False):
        self.root, self.pool, self.busy = root, ThreadPoolExecutor(max_workers=1, thread_name_prefix="neon"), None
        self.stopping, self.stop = False, stop  # `stop`: serve's signal, seen before the loop ends

    def _stopped(self) -> bool:
        return self.stopping or bool(self.stop())

    def kick(self) -> None:
        if not self._stopped() and (self.busy is None or self.busy.done()):
            self.busy = self.pool.submit(self._run)

    def _run(self) -> dict:
        conn = store.connect(self.root / ".maestro")
        try:
            return work(self.root, conn, self._stopped)
        finally:
            conn.close()

    def close(self) -> None:
        """Let the item in hand finish (it applies nothing half-way) and start no other; the rest stays
        pending for the next `serve`."""
        self.stopping = True
        self.pool.shutdown(wait=True, cancel_futures=True)
