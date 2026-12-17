"""`flow drive ID [--max-rounds N] [--retry-failed-lead]`: run a submitted run headlessly on its pinned
adapters (A, B or C) until `done`, `needs_decision` or another stop. This is the one A/B/C loop;
`flow demo` uses it.

Each pass reads the run's state from the DB and does the next step only:
  specified/implementing/validating -> the lead call of every unblocked task that still owes one,
      mode C `ready` of the unblocked tasks (existing ready records are reused), then `review`
      unless an open question blocks a task (stop `waiting_for_question`: nothing is done that would
      make the person's answer stale);
  reviewing  -> wait for the current round's jobs (a finished round whose next phase did not start
      is advanced with `resume`, never `--restart`);
  responding -> answer, by POLICY, the round's jobs that have no response yet.

Lead calls are reserved in `lead_calls`, one row per (run, plan version, task, slot, attempt): slot n
is the task's n-th implementation under that plan (1 + the review rounds that found something in its
scope). The reservation is inserted by the guard of the transaction that also inserts the invocation
row, so two drives never call the same slot twice. A slot is done only when its runtime commit
landed (`lead_committed`). An attempt with no result (`lead_call_in_flight`), a failed call, or a
successful call whose changes were not committed (`lead_call_failed`) stops the drive; another attempt
needs `--retry-failed-lead` (recorded as `lead_retry_selected`). After `lead_no_changes` the run waits
for a person's decision; once it is back to implementing, the slot gets a new attempt.
Failed review jobs are left to `resume --restart` (a new call is the user's choice).

Finding policy `answer_fixed` (the only one): every finding is answered "fixed" and reaches the
lead's next prompt. Each answer carries NOTE and a `drive_findings_answered` event, so metrics can
tell policy answers from a person's.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import MaestroError, integration, questions, reviews, store
from .runs import TERMINAL

POLICY = "answer_fixed"
NOTE = f"maestro drive policy {POLICY}: answered fixed without inspection; the finding goes to the lead's next prompt"
STOP_STATES = TERMINAL | {"needs_decision", "interrupted", "draft"}
ERROR_DETAILS = ("failure", "next_command", "used", "cap", "tasks", "job_id", "questions")
FLOW = reviews.FLOW
SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_calls (
  run_id TEXT NOT NULL,
  plan_version INTEGER NOT NULL,
  task_id TEXT NOT NULL,
  slot INTEGER NOT NULL,              -- the task's n-th implementation under this plan version
  attempt INTEGER NOT NULL,           -- 1; +1 only by an explicit retry or after lead_no_changes
  job_id TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, plan_version, task_id, slot, attempt)
);
"""


def _slot(root: Path, conn, run, task_id: str) -> int:
    jobs = conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND plan_version=? AND scope_id=? AND state='done'",
                        (run["run_id"], run["plan_version"], task_id)).fetchall()
    return 1 + len({j["round"] for j in jobs if reviews._findings(conn, root, j)})


def _outcome(conn, run_id: str, job_id: str) -> tuple[str, str | None]:
    """committed | no_changes | in_flight | failed (with the failure kind) for one reserved lead call."""
    for (t,) in conn.execute("SELECT type FROM events WHERE run_id=? AND type IN ('lead_committed','lead_no_changes')"
                             " AND json_extract(payload, '$.job_id')=?", (run_id, job_id)):
        return ("committed" if t == "lead_committed" else "no_changes"), None
    row = conn.execute("SELECT ok, result FROM invocations WHERE run_id=? AND job_id=?", (run_id, job_id)).fetchone()
    if row is None or row["ok"] is None:
        return "in_flight", None
    if not row["ok"]:
        return "failed", (json.loads(row["result"]) if row["result"] else {}).get("failure") or "unknown"
    return "failed", "not_committed"  # the call succeeded, its changes never became a runtime commit


def lead_status(root: Path, conn, run, task_id: str) -> dict:
    """{"status": owed|done|in_flight|failed, "slot", "attempt" (the next one if owed, else the last), ...}."""
    slot = _slot(root, conn, run, task_id)
    last = conn.execute("SELECT attempt, job_id FROM lead_calls WHERE run_id=? AND plan_version=? AND task_id=?"
                        " AND slot=? ORDER BY attempt DESC LIMIT 1",
                        (run["run_id"], run["plan_version"], task_id, slot)).fetchone()
    if last is None:
        return {"status": "owed", "slot": slot, "attempt": 1}
    outcome, failure = _outcome(conn, run["run_id"], last["job_id"])
    if outcome == "no_changes":  # the run was parked; only a person's decision brought it back here
        return {"status": "owed", "slot": slot, "attempt": last["attempt"] + 1}
    status = "done" if outcome == "committed" else outcome
    return {"status": status, "slot": slot, "attempt": last["attempt"], "job_id": last["job_id"], "failure": failure}


def _reserve(root: Path, run_id: str, plan_version: int, task_id: str, slot: int, attempt: int):
    """Guard for lead_implement: inside the reserving transaction, the slot and attempt must still be free."""
    def guard(c, job_id: str) -> None:
        run = store.get_run(c, run_id)
        if run["plan_version"] != plan_version or _slot(root, c, run, task_id) != slot:
            raise MaestroError("the run moved on before the lead call was reserved", code="version_conflict")
        have = c.execute("SELECT COALESCE(MAX(attempt), 0) FROM lead_calls WHERE run_id=? AND plan_version=? AND"
                         " task_id=? AND slot=?", (run_id, plan_version, task_id, slot)).fetchone()[0]
        if have != attempt - 1:
            raise MaestroError(f"lead call {task_id} slot {slot} is already reserved (another drive)",
                               code="lead_call_reserved", task_id=task_id)
        c.execute("INSERT INTO lead_calls VALUES (?,?,?,?,?,?,?)",
                  (run_id, plan_version, task_id, slot, attempt, job_id, store.now()))
    return guard


def _event(conn, run_id: str, type_: str, payload: dict) -> None:
    with store.tx(conn):
        store.append_event(conn, run_id, type_, payload)


def _wait_round(root: Path, conn, run_id: str) -> bool:
    """Wait for every unfinished job of the current round; False if none was unfinished."""
    jobs = reviews.round_jobs(conn, run_id, store.get_run(conn, run_id)["plan_version"])
    pending = [j["job_id"] for j in jobs if j["state"] != "done"]
    error = None
    for job_id in pending:  # every job settles before a failure (review_job_failed / _interrupted) is raised
        deadline = time.monotonic() + 2 * reviews._budget(root).timeout_s + 60
        try:
            while reviews.wait(root, conn, run_id, job_id)["state"] != "done":
                if time.monotonic() > deadline:
                    raise MaestroError(f"review job {job_id} did not finish", code="drive_timeout", job_id=job_id)
        except MaestroError as e:
            error = error or e
    if error:
        raise error
    return bool(pending)


def _implement(root: Path, conn, run_id: str, tasks: list[str], parallel: bool, retry: set | None) -> dict:
    """Owed lead calls and (mode C) ready records of the unblocked tasks. Returns {task: ready reused}.
    `retry`: tasks still allowed one more attempt after a failed call (--retry-failed-lead), consumed here."""
    blocked = questions.blocked_tasks(conn, run_id)
    for t in tasks:
        if t in blocked:
            continue
        run = store.get_run(conn, run_id)
        st = lead_status(root, conn, run, t)
        if st["status"] == "done":
            continue
        if st["status"] == "in_flight":
            raise MaestroError(f"a lead call of {t} has no recorded result (killed, or another drive is running); "
                               "check the worktree before anything calls the lead again",
                               code="lead_call_in_flight", job_id=st["job_id"])
        attempt = st["attempt"]
        if st["status"] == "failed":
            if retry is None or t not in retry:
                raise MaestroError(f"the lead call {st['job_id']} of {t} failed ({st['failure']}); it is never repeated "
                                   "automatically", code="lead_call_failed", failure=st["failure"], job_id=st["job_id"],
                                   next_command=f"{FLOW} drive {run_id} --retry-failed-lead")
            retry.discard(t)
            attempt += 1
            _event(conn, run_id, "lead_retry_selected", {"task_id": t, "slot": st["slot"], "attempt": attempt,
                                                         "previous_job_id": st["job_id"], "failure": st["failure"]})
        try:
            reviews.lead_implement(root, conn, run_id, t,
                                   guard=_reserve(root, run_id, run["plan_version"], t, st["slot"], attempt))
        except MaestroError as e:
            if e.code != "implement_failed":
                raise
            raise MaestroError(f"the lead call of {t} failed ({e.details.get('failure')})", code="lead_call_failed",
                               failure=e.details.get("failure"), job_id=lead_status(
                                   root, conn, store.get_run(conn, run_id), t).get("job_id"),
                               next_command=f"{FLOW} drive {run_id} --retry-failed-lead") from None
    ready = {t: integration.ready(root, conn, run_id, t)["reused"] for t in tasks if t not in blocked} \
        if parallel else {}
    if waiting := questions.open_blockers(conn, run_id):
        raise MaestroError(f"open questions block {sorted(blocked)}: answer them, then drive again",
                           code="waiting_for_question", questions=waiting, tasks=sorted(blocked),
                           next_command=reviews.next_command(conn, run_id))
    return ready


def _respond(root: Path, conn, run_id: str, ready_reused: dict) -> dict:
    run = store.get_run(conn, run_id)
    jobs = reviews.round_jobs(conn, run_id, run["plan_version"])
    found, resp = [], None
    for j in jobs:
        findings = reviews._findings(conn, root, j)
        found += [{"scope_id": j["scope_id"], **{k: f[k] for k in ("id", "severity", "location")}} for f in findings]
        if conn.execute("SELECT 1 FROM responses WHERE job_id=? AND stale=0", (j["job_id"],)).fetchone():
            continue  # already answered (by a person or an earlier drive): never answered twice
        resp = reviews.respond(root, conn, run_id, {
            "job_id": j["job_id"], "scope_id": j["scope_id"], "candidate_id": j["candidate_id"],
            "responses": [{"finding_id": f["id"], "status": "fixed", "note": NOTE} for f in findings]})
        if not resp.get("idempotent"):  # ponytail: event after respond's tx; the response note is authoritative
            _event(conn, run_id, "drive_findings_answered",
                   {"job_id": j["job_id"], "policy": POLICY, "finding_ids": [f["id"] for f in findings]})
    cand = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND candidate_id=?",
                        (run_id, jobs[0]["candidate_id"])).fetchone()
    out = {"round": jobs[0]["round"], "job_id": jobs[0]["job_id"], "candidate_sha": cand and cand[0],
           "findings": found, "jobs": [{k: j[k] for k in ("job_id", "scope_id", "reviewer", "phase")} for j in jobs],
           "after_respond": store.get_run(conn, run_id)["state"]}
    return {**out, "ready_reused": ready_reused} if ready_reused else out


def drive(root: Path, conn, run_id: str, max_rounds: int | None = None, retry_failed_lead: bool = False) -> dict:
    """Drive `run_id` until a stop. Returns {run_id, state, outcome, rounds, policy, metrics}."""
    from . import metrics  # late: metrics imports this module
    conn.executescript(SCHEMA)
    run = store.get_run(conn, run_id)
    if run["plan_version"] is None:
        raise MaestroError("the run has no submitted plan", code="no_plan",
                           next_command=reviews.next_command(conn, run_id))
    if max_rounds is not None and max_rounds < 1:
        raise MaestroError("--max-rounds must be at least 1", code="invalid_input")
    plan = reviews.plan_of(conn, root, run)
    parallel = plan["mode"] == "parallel"
    tasks = [t["task_id"] for t in plan["tasks"]] if parallel else [reviews.lead_task(plan)["task_id"]]
    driving = run["state"] not in STOP_STATES
    if driving:
        _event(conn, run_id, "drive_started", {"policy": POLICY, "max_rounds": max_rounds})
    rounds, started, ready_reused, outcome = [], 0, {}, None
    retry = set(tasks) if retry_failed_lead else None  # one more attempt per task, for this drive only
    while outcome is None:
        before = (store.get_run(conn, run_id)["state"], store.last_seq(conn, run_id))
        try:
            reviews.reconcile(conn, run_id)
            state = store.get_run(conn, run_id)["state"]
            if state in STOP_STATES:
                outcome = {"stopped": state}
            elif state in ("specified", "implementing", "validating"):
                if max_rounds is not None and started >= max_rounds:
                    outcome = {"stopped": "max_rounds", "max_rounds": max_rounds}
                    break
                ready_reused = _implement(root, conn, run_id, tasks, parallel, retry)
                req = reviews.request_review(root, conn, run_id)
                if req.get("integration_prepared"):  # integrator glue: a headless integrator adds none
                    req = reviews.request_review(root, conn, run_id)
                if req["state"] != "reviewing":
                    outcome = {"stopped": "review_not_started", "state": req["state"], "reason": req.get("reason")}
                    break
                started += 1
                _wait_round(root, conn, run_id)
            elif state == "reviewing":
                if not _wait_round(root, conn, run_id):  # all done, the next phase not started (worker stopped)
                    reviews.resume(root, conn, run_id)
            elif state == "responding":
                rounds.append(_respond(root, conn, run_id, ready_reused))
                ready_reused = {}
        except MaestroError as e:
            outcome = {"stopped": e.code, "message": str(e),
                       **{k: v for k, v in e.details.items() if k in ERROR_DETAILS}}
        if outcome is None and (store.get_run(conn, run_id)["state"], store.last_seq(conn, run_id)) == before:
            outcome = {"stopped": "no_progress", "state": before[0]}
    state = store.get_run(conn, run_id)["state"]
    if driving:
        _event(conn, run_id, "drive_stopped", {"policy": POLICY, "state": state, "outcome": outcome})
    path = metrics.write(root, conn, run_id) if state in metrics.WRITE_STATES else None
    parked = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='decision_required' ORDER BY seq DESC"
                          " LIMIT 1", (run_id,)).fetchone() if state == "needs_decision" else None
    return {"run_id": run_id, "state": state, "outcome": outcome, "policy": POLICY, "rounds": rounds,
            "decision_reason": parked and json.loads(parked[0]).get("reason"),
            "next_command": reviews.next_command(conn, run_id), "metrics": path and str(path)}
