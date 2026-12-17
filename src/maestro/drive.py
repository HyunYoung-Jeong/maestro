"""`flow drive ID [--max-rounds N]`: run a submitted run headlessly on its pinned adapters (A, B or C)
until `done`, `needs_decision` or another stop. This is the one A/B/C loop; `flow demo` uses it.

Each pass reads the run's state from the DB and does the next step only:
  specified/implementing/validating -> the lead call of every task that still owes one, mode C
      `ready` (existing ready records are reused), then `review`;
  reviewing  -> wait for the current round's jobs (a finished round whose next phase did not start
      is advanced with `resume`, never `--restart`);
  responding -> answer every finding of the round by POLICY.
Resumable: a task owes a lead call only when its successful, changing lead calls under the current
plan version (`lead_invocation` events) are fewer than 1 + the review rounds that found something in
its scope. So a rerun after any stop continues without repeating a provider call. A lead call with
no recorded result (killed, or another drive still running) stops the drive: it is never repeated
blindly. Failed review jobs are left to `resume --restart` (a new call is the user's choice).

Finding policy `answer_fixed` (the only one): every finding is answered "fixed" and reaches the
lead's next prompt. Each answer carries NOTE and a `drive_findings_answered` event, so metrics can
tell policy answers from a person's.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import MaestroError, integration, reviews, store
from .runs import TERMINAL

POLICY = "answer_fixed"
NOTE = f"maestro drive policy {POLICY}: answered fixed without inspection; the finding goes to the lead's next prompt"
STOP_STATES = TERMINAL | {"needs_decision", "interrupted", "draft"}
ERROR_DETAILS = ("failure", "next_command", "used", "cap", "tasks", "job_id")


def _plan_seq(conn, run_id: str, plan_version: int) -> int:
    """Seq of the submit that made `plan_version` current: lead calls before it belong to an older plan."""
    for seq, payload in conn.execute("SELECT seq, payload FROM events WHERE run_id=? AND type IN"
                                     " ('spec_confirmed','spec_or_plan_changed') ORDER BY seq DESC", (run_id,)):
        if json.loads(payload).get("plan_version") == plan_version:
            return seq
    return 0


def lead_calls_owed(root: Path, conn, run, task_id: str) -> int:
    """How many lead calls `task_id` still owes under the run's current plan (0 or 1)."""
    run_id, pv = run["run_id"], run["plan_version"]
    prefix = f"lead-{task_id}-"
    in_flight = conn.execute("SELECT job_id FROM invocations WHERE run_id=? AND method='implement' AND ok IS NULL"
                             " AND substr(job_id, 1, ?)=?", (run_id, len(prefix), prefix)).fetchall()
    if in_flight:
        raise MaestroError(f"a lead call of {task_id} has no recorded result (killed, or another drive is "
                           "running); check the worktree before anything calls the lead again",
                           code="lead_call_in_flight", job_id=in_flight[0][0])
    since = _plan_seq(conn, run_id, pv)
    events = [(r[0], json.loads(r[1])) for r in conn.execute(
        "SELECT type, payload FROM events WHERE run_id=? AND seq>? AND type IN ('lead_invocation','lead_no_changes')",
        (run_id, since))]
    unchanged = {p["job_id"] for t, p in events if t == "lead_no_changes"}
    done = sum(1 for t, p in events if t == "lead_invocation" and p.get("ok") and p["job_id"].startswith(prefix)
               and p["job_id"] not in unchanged)
    jobs = conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND plan_version=? AND scope_id=? AND state='done'",
                        (run_id, pv, task_id)).fetchall()
    rework = len({j["round"] for j in jobs if reviews._findings(conn, root, j)})
    return max(0, 1 + rework - done)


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


def _implement(root: Path, conn, run_id: str, tasks: list[str], parallel: bool) -> dict:
    """Owed lead calls, then (mode C) every task's ready record. Returns {task: ready reused}."""
    for t in tasks:
        if lead_calls_owed(root, conn, store.get_run(conn, run_id), t):
            reviews.lead_implement(root, conn, run_id, t)
    return {t: integration.ready(root, conn, run_id, t)["reused"] for t in tasks} if parallel else {}


def _respond(root: Path, conn, run_id: str, ready_reused: dict) -> dict:
    run = store.get_run(conn, run_id)
    jobs = reviews.round_jobs(conn, run_id, run["plan_version"])
    found, resp = [], None
    for j in jobs:
        findings = reviews._findings(conn, root, j)
        found += [{"scope_id": j["scope_id"], **{k: f[k] for k in ("id", "severity", "location")}} for f in findings]
        resp = reviews.respond(root, conn, run_id, {
            "job_id": j["job_id"], "scope_id": j["scope_id"], "candidate_id": j["candidate_id"],
            "responses": [{"finding_id": f["id"], "status": "fixed", "note": NOTE} for f in findings]})
        if not resp.get("idempotent"):
            _event(conn, run_id, "drive_findings_answered",
                   {"job_id": j["job_id"], "policy": POLICY, "finding_ids": [f["id"] for f in findings]})
    cand = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND candidate_id=?",
                        (run_id, jobs[0]["candidate_id"])).fetchone()
    out = {"round": jobs[0]["round"], "job_id": jobs[0]["job_id"], "candidate_sha": cand and cand[0],
           "findings": found, "jobs": [{k: j[k] for k in ("job_id", "scope_id", "reviewer", "phase")} for j in jobs],
           "after_respond": store.get_run(conn, run_id)["state"]}
    return {**out, "ready_reused": ready_reused} if ready_reused else out


def drive(root: Path, conn, run_id: str, max_rounds: int | None = None) -> dict:
    """Drive `run_id` until a stop. Returns {run_id, state, outcome, rounds, policy, metrics}."""
    from . import metrics  # late: metrics imports this module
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
                ready_reused = _implement(root, conn, run_id, tasks, parallel)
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
