"""Periodic and on-demand run reports (spec 4.7 "정기 보고"), built deterministically by the runtime
(an optional Neon or Hydrogen draft is used only when it matches the runtime's numbers).

`[reporting] interval_minutes` (default 60). Interval k = floor((now - run created_at) / interval).
`tick(now)` writes at most one periodic report per (run, k), only when work/decision events
happened since the last periodic report; several missed intervals merge into one; a restart
finds the same key and schedules nothing new. Done/cancelled runs stop periodic reports; a done
run gets one immediate final report. `summary()` (used by `flow report` and Slack status
queries) never moves the periodic cursor. Reports go to the Slack outbox.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import MaestroError, __version__
from . import reviews, store

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
  run_id TEXT NOT NULL,
  report_key TEXT NOT NULL,          -- periodic:<k> | final
  from_seq INTEGER NOT NULL,         -- exclusive
  to_seq INTEGER NOT NULL,           -- inclusive: the periodic cursor
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, report_key)
);
"""

DEFAULT_INTERVAL = 60
# Polls and message traffic are not progress.
NOISE = ("review_polled", "report_recorded", "question_merged")
NOISE_PREFIX = ("slack_",)


def interval_minutes(root: Path) -> float:
    v = reviews.config(root).get("reporting", {}).get("interval_minutes", DEFAULT_INTERVAL)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        raise MaestroError("[reporting] interval_minutes must be a positive number", code="invalid_config")
    return v


def _cursor(conn, run_id: str) -> int:
    row = conn.execute("SELECT MAX(to_seq) FROM reports WHERE run_id=? AND report_key LIKE 'periodic:%'",
                       (run_id,)).fetchone()
    return row[0] or 0


def _progress(conn, run_id: str, after: int) -> list:
    rows = conn.execute("SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, after)).fetchall()
    return [r for r in rows if r["type"] not in NOISE and not r["type"].startswith(NOISE_PREFIX)]


def summary(root: Path, conn, run_id: str, after: int | None = None) -> dict:
    """Allowlisted fields only (ids, counts, states); no diffs, logs or free text from models."""
    from . import questions
    run = store.get_run(conn, run_id)
    after = _cursor(conn, run_id) if after is None else after
    events = _progress(conn, run_id, after)
    types = [e["type"] for e in events]
    plan = reviews.plan_of(conn, root, run) if run["plan_version"] else None
    resolved = []
    for e in events:
        if e["type"] == "question_answered":
            p = json.loads(e["payload"])
            resolved.append({"question_id": p["question_id"], "source": p["source"], "choice": p.get("choice")})
    open_qs = [{"question_id": q["question_id"], "route": q["route"], "state": q["state"], "slack_ts": q["slack_ts"]}
               for q in conn.execute("SELECT * FROM questions WHERE run_id=? AND state IN ('open','held') ORDER BY n",
                                     (run_id,))]
    budget = None
    if plan:
        max_rounds, _ = reviews._limits(conn, run_id, plan)
        used = conn.execute("SELECT COALESCE(MAX(round), 0) FROM review_jobs WHERE run_id=? AND plan_version=?",
                            (run_id, run["plan_version"])).fetchone()[0]
        budget = {"review_rounds_used": used, "max_review_rounds": max_rounds}
    return {"run_id": run_id, "state": run["state"], "mode": plan["mode"] if plan else None,
            "since_seq": after, "to_seq": events[-1]["seq"] if events else after, "changes": len(events),
            "completed": {"review_jobs_done": types.count("review_job_done"),
                          "validations": types.count("validation_recorded"),
                          "tasks_resumed": types.count("task_resumed"),
                          "run_done": "completion_verified" in types},
            "resolved_questions": resolved,
            "in_progress": {"state": run["state"], "waiting_tasks": questions.blocked_tasks(conn, run_id)},
            "decisions_needed": [q for q in open_qs if q["route"] in questions.PERSON],
            "review_budget": budget}


def render(s: dict) -> str:
    from .questions import redact
    lines = [f"[{s['run_id']}] {s['state']} · mode {s['mode']} · {s['changes']} changes"]
    c = s["completed"]
    lines.append(f"done: reviews {c['review_jobs_done']}, validations {c['validations']}, "
                 f"resumed {c['tasks_resumed']}" + (" · run complete" if c["run_done"] else ""))
    if s["resolved_questions"]:
        lines.append("resolved: " + ", ".join(f"{q['question_id']} ({q['source']})" for q in s["resolved_questions"]))
    if s["in_progress"]["waiting_tasks"]:
        lines.append("waiting: " + ", ".join(f"{t} on {'/'.join(q)}" for t, q in s["in_progress"]["waiting_tasks"].items()))
    if s["decisions_needed"]:
        lines.append("needs your decision: " + ", ".join(q["question_id"] for q in s["decisions_needed"]))
    if s["review_budget"]:
        b = s["review_budget"]
        lines.append(f"review rounds {b['review_rounds_used']}/{b['max_review_rounds']}")
    return redact("\n".join(lines))


def drafter(root: Path) -> str | None:
    """`[reporting] drafter`: the role that drafts report text (human_interface = Neon or
    operations_assistant = Hydrogen); unset = the deterministic text only, no model call."""
    v = reviews.config(root).get("reporting", {}).get("drafter")
    if v not in (None, "human_interface", "operations_assistant"):
        raise MaestroError("[reporting] drafter must be human_interface or operations_assistant", code="invalid_config")
    return v


def draft_truth(conn, s: dict) -> dict:
    """The values a draft may reference: the summary, the report period and the runtime version
    (dates and versions only ever come from here, never from the model)."""
    ts = lambda seq: (conn.execute("SELECT ts FROM events WHERE seq=?", (seq,)).fetchone() or [None])[0]
    start = ts(s["since_seq"]) if s["since_seq"] else \
        (conn.execute("SELECT created_at FROM runs WHERE run_id=?", (s["run_id"],)).fetchone() or [None])[0]
    return {**s, "report": {"period_start": start, "period_end": ts(s["to_seq"]) or start,
                            "generated_at": store.now()},
            "runtime": {"version": __version__}}


def draft(root: Path, conn, run_id: str, s: dict) -> dict | None:
    """Model-drafted text for summary `s`: the model writes `{path}` / `{id:X}` placeholders and the
    runtime fills in its own values (with their own labels); any literal digit, unknown placeholder,
    link or error means the deterministic text is used and the reason recorded. Runs outside any
    transaction."""
    try:
        role = drafter(root)
    except MaestroError as e:  # a bad drafter setting never stops the report itself
        return {"role": None, "used": False, "failure": f"draft_error: {e.code}: {e}"[:500]}
    if role is None:
        return None
    info = {"role": role, "used": False}
    try:
        from . import specialists  # late: specialists imports this module's callers
        run = store.get_run(conn, run_id)
        truth = draft_truth(conn, s)
        res, attempts = specialists.call(
            root, conn, run, role, "report_draft", f"report-{run_id}-{s['to_seq']}",
            {"summary.json": json.dumps(specialists.redact_deep(truth), indent=1, ensure_ascii=False)},
            specialists.DRAFT_SCHEMA, specialists.placeholder_prompt(specialists.PROMPTS["report_draft"], truth))
    except Exception as e:  # noqa: BLE001  optional drafting never stops the report itself
        return {**info, "failure": f"draft_error: {getattr(e, 'code', type(e).__name__)}: {e}"[:500]}
    info["attempts"] = attempts
    if res is None or not res.ok:
        return {**info, "failure": res.failure if res is not None else (attempts[-1].get("refused") if attempts else None)}
    text, problems = specialists.render_draft(res.payload["text"], truth)
    if problems:
        return {**info, "mismatches": problems}
    return {**info, "used": True, "template": res.payload["text"], "text": text}


def _record(root, conn, run_id, key: str, s: dict, drafted: dict | None = None) -> dict:
    """Inside tx: report row + outbox item (one per key, so a restart never sends it twice)."""
    from .slack_bridge import enqueue
    from .questions import redact
    text = redact(drafted["text"]) if drafted and drafted["used"] else render(s)
    record = {**s, "draft": {k: v for k, v in drafted.items() if k != "text"}} if drafted else s
    conn.execute("INSERT INTO reports VALUES (?,?,?,?,?,?)",
                 (run_id, key, s["since_seq"], s["to_seq"], json.dumps(record), store.now()))
    if not (key == "final" and _autopilot_told_done(conn, run_id)):  # one "run finished" message on Slack
        enqueue(conn, f"report:{run_id}:{key}", run_id, None, "report", text)
    store.append_event(conn, run_id, "report_recorded",
                       {"report_key": key, "to_seq": s["to_seq"], "drafted": bool(drafted and drafted["used"]),
                        "draft_mismatches": (drafted or {}).get("mismatches")})
    return {"report_key": key, **record, "text": text}


def _autopilot_told_done(conn, run_id: str) -> bool:
    """The autopilot already reported this run's completion (its message carries the SHA and result.md)."""
    return conn.execute("SELECT 1 FROM continuations WHERE run_id=? AND state='done' AND"
                        " json_extract(detail, '$.state')='done'", (run_id,)).fetchone() is not None


def _due(root: Path, conn, run_id: str, now: datetime) -> tuple[str, dict] | None:
    """Inside tx: (report key, summary) of the report due now, if any."""
    run = store.get_run(conn, run_id)
    exists = lambda key: conn.execute("SELECT 1 FROM reports WHERE run_id=? AND report_key=?",
                                      (run_id, key)).fetchone()
    if run["state"] in ("done", "cancelled"):
        if run["state"] == "done" and not exists("final"):  # final result: immediately
            return "final", summary(root, conn, run_id)
        return None
    k = int((now - datetime.fromisoformat(run["created_at"])).total_seconds() // (interval_minutes(root) * 60))
    last = conn.execute("SELECT MAX(CAST(substr(report_key, 10) AS INTEGER)) FROM reports WHERE run_id=? AND"
                        " report_key LIKE 'periodic:%'", (run_id,)).fetchone()[0] or 0
    if k < 1 or k <= last:
        return None
    s = summary(root, conn, run_id)
    if not s["changes"]:  # nothing changed: skip this interval
        return None
    return f"periodic:{k}", s  # missed intervals merge into this one


def tick(root: Path, conn, run_id: str, now: datetime | None = None) -> dict | None:
    """Called by the scheduler loop (and tests, with a fake clock). Returns the report written, if any.
    A drafted text is used only for exactly the summary it was checked against."""
    now = now or datetime.now(timezone.utc)
    with store.tx(conn):
        due = _due(root, conn, run_id, now)
    if due is None:
        return None
    drafted = draft(root, conn, run_id, due[1])
    with store.tx(conn):
        again = _due(root, conn, run_id, now)
        if again is None:
            return None
        return _record(root, conn, run_id, again[0], again[1], drafted if again == due else None)
