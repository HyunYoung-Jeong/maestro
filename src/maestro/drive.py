"""`flow drive ID [--max-rounds N] [--retry-failed-lead]`: run a submitted run headlessly on its pinned
adapters (A, B or C) until `done`, `needs_decision` or another stop. This is the one A/B/C loop;
`flow demo` uses it.

One drive per run: `drive` holds an exclusive non-blocking lock on `.maestro/runs/<run>/drive.lock`
for its whole duration; a second one returns `drive_busy` at once.

Each pass reads the run's state from the DB and does the next step only:
  specified/implementing/validating -> under the plan version pinned for the drive: the owed lead
      call of every task not blocked by an open question, mode C `ready` of those tasks (existing
      ready records are reused), then `review` once every task's slot is committed. A question read
      at the point of use skips its task; the pass then stops with `waiting_for_question` (or, if it
      was answered meanwhile, runs again so the task's owed work is done). A new plan version stops
      the drive with `plan_changed`; versions are never mixed;
  reviewing  -> wait for the current round's jobs (a finished round whose next phase did not start
      is advanced with `resume`, never `--restart`);
  responding -> answer, by POLICY, the round's jobs that have no response yet.

Lead calls: `reviews.lead_implement` reserves each call (`lead_calls`) in the transaction that
inserts its invocation row and refuses unless the slot is owed (reviews._reserve_lead). A failed or
uncommitted attempt stops the drive with `lead_call_failed`; another attempt needs
`--retry-failed-lead` (recorded as `lead_retry_selected`). Failed review jobs are left to
`resume --restart` (a new call is the user's choice).

Finding policy `answer_fixed` (the only one): every finding is answered "fixed" and reaches the
lead's next prompt. Each answer carries NOTE and a `drive_findings_answered` event, so metrics can
tell policy answers from a person's.
"""

from __future__ import annotations

import fcntl
import json
import sys
import time
from pathlib import Path

from . import MaestroError, integration, questions, reviews, store
from .adapters import interactive
from .runs import TERMINAL

POLICY = "answer_fixed"
NOTE = f"maestro drive policy {POLICY}: answered fixed without inspection; the finding goes to the lead's next prompt"
STOP_STATES = TERMINAL | {"needs_decision", "interrupted", "draft"}
ERROR_DETAILS = ("failure", "next_command", "used", "cap", "tasks", "job_id", "questions")
FLOW = reviews.FLOW


def _event(conn, run_id: str, type_: str, payload: dict) -> None:
    with store.tx(conn):
        store.append_event(conn, run_id, type_, payload)


def _relay(log: Path, told: int) -> int:
    """Pass on the review worker's `[maestro]` notes (an app asking for folder trust, a menu): the worker
    runs in the background, so its own messages reach only its log. Returns the notes relayed so far."""
    try:
        notes = [line for line in log.read_text("utf-8", "replace").splitlines() if line.startswith("[maestro]")]
    except OSError:
        return told
    for line in notes[told:]:
        print(line, file=sys.stderr, flush=True)
    return len(notes)


def _wait_round(root: Path, conn, run_id: str) -> bool:
    """Wait for every unfinished job of the current round; False if none was unfinished."""
    jobs = reviews.round_jobs(conn, run_id, store.get_run(conn, run_id)["plan_version"])
    pending = [j["job_id"] for j in jobs if j["state"] != "done"]
    error = None
    byid = {j["job_id"]: j for j in jobs}
    logs = {j: reviews._job_dir(root, byid[j]) / "worker.log" for j in pending}
    told = dict.fromkeys(pending, 0)

    def relay():  # every pending review's notes, not only the one waited on
        for j in pending:
            told[j] = _relay(logs[j], told[j])
    for job_id in pending:  # every job settles before a failure (review_job_failed / _interrupted) is raised
        spec = json.loads(byid[job_id]["spec"]) if byid[job_id]["spec"] else {}
        t = interactive.timeout_s(root) if reviews._interactive(spec) else reviews._budget(root).timeout_s
        deadline = time.monotonic() + 2 * t + 60  # an interactive review may first wait for its pane
        try:
            while reviews.wait(root, conn, run_id, job_id)["state"] != "done":
                relay()
                if time.monotonic() > deadline:
                    raise MaestroError(f"review job {job_id} did not finish", code="drive_timeout", job_id=job_id)
        except MaestroError as e:
            error = error or e
        finally:
            relay()  # a job that failed (a trust prompt, then the timeout) still shows why
    if error:
        raise error
    return bool(pending)


def _implement(root: Path, conn, run_id: str, tasks: list[str], parallel: bool, pv: int, retry: set) -> dict:
    """One pass under plan version `pv`: owed lead calls and (mode C) ready records of the tasks no open
    question blocks, read at each use. Returns {task: ready reused}; raises waiting_for_question when a
    task stays blocked. `retry`: tasks allowed one more attempt of a failed call, consumed here."""
    while True:
        skipped = []
        for t in tasks:
            if reviews.task_blockers(conn, run_id, t):
                skipped.append(t)
                continue
            run = store.get_run(conn, run_id)
            if run["plan_version"] != pv:
                raise MaestroError(f"plan v{run['plan_version']} replaced v{pv} during the drive", code="plan_changed")
            st = reviews.lead_slot_status(root, conn, run, t)
            if st["status"] == "done":
                continue
            try:
                reviews.lead_implement(root, conn, run_id, t, plan_version=pv, retry=t in retry)
            except MaestroError as e:
                if e.code == "waiting_for_question":  # asked between the check and the reservation
                    skipped.append(t)
                    continue
                if e.code != "implement_failed":
                    raise
                st = reviews.lead_slot_status(root, conn, store.get_run(conn, run_id), t)
                raise MaestroError(f"the lead call of {t} failed ({e.details.get('failure')})", code="lead_call_failed",
                                   failure=e.details.get("failure"), job_id=st.get("job_id"),
                                   next_command=f"{FLOW} drive {run_id} --retry-failed-lead") from None
            finally:
                retry.discard(t)
        ready = {}
        if parallel:
            for t in tasks:
                if t in skipped:
                    continue
                try:
                    ready[t] = integration.ready(root, conn, run_id, t, plan_version=pv)["reused"]
                except MaestroError as e:
                    if e.code != "waiting_for_question":
                        raise
                    skipped.append(t)
        if not skipped and not questions.open_blockers(conn, run_id):
            break
        if waiting := questions.open_blockers(conn, run_id):
            raise MaestroError(f"open questions block {sorted(set(skipped))}: answer them, then drive again",
                               code="waiting_for_question", questions=waiting, tasks=sorted(set(skipped)),
                               next_command=reviews.next_command(conn, run_id))
        # every skipped task's question was answered meanwhile: run the pass again for its owed work
    run = store.get_run(conn, run_id)
    if run["plan_version"] != pv:
        raise MaestroError(f"plan v{run['plan_version']} replaced v{pv} during the drive", code="plan_changed")
    if pending := [t for t in tasks if reviews.lead_slot_status(root, conn, run, t)["status"] != "done"]:
        raise MaestroError(f"lead work still owed for {pending}", code="lead_work_pending", tasks=pending)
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
            "responses": [{"finding_id": f["id"], "status": "fixed", "note": NOTE}
                          for f in reviews._open_findings(conn, root, j)]})
        if not resp.get("idempotent"):  # ponytail: event after respond's tx; the response note is authoritative
            _event(conn, run_id, "drive_findings_answered",
                   {"job_id": j["job_id"], "policy": POLICY,
                    "finding_ids": [f["id"] for f in reviews._open_findings(conn, root, j)]})
    cand = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND candidate_id=?",
                        (run_id, jobs[0]["candidate_id"])).fetchone()
    out = {"round": jobs[0]["round"], "job_id": jobs[0]["job_id"], "candidate_sha": cand and cand[0],
           "findings": found, "jobs": [{k: j[k] for k in ("job_id", "scope_id", "reviewer", "phase")} for j in jobs],
           "after_respond": store.get_run(conn, run_id)["state"]}
    return {**out, "ready_reused": ready_reused} if ready_reused else out


def drive(root: Path, conn, run_id: str, max_rounds: int | None = None, retry_failed_lead: bool = False) -> dict:
    """Drive `run_id` until a stop. Returns {run_id, state, outcome, rounds, policy, metrics}."""
    run = store.get_run(conn, run_id)
    lock = open(reviews._run_dir(root, run_id) / "drive.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise MaestroError("another drive of this run is running", code="drive_busy") from None
    try:
        return _drive(root, conn, run_id, max_rounds, retry_failed_lead)
    finally:
        lock.close()  # releases the lock


def _drive(root: Path, conn, run_id: str, max_rounds: int | None, retry_failed_lead: bool) -> dict:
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
    retry = set(tasks) if retry_failed_lead else set()  # one more attempt per task, for this drive only
    pv = run["plan_version"]  # pinned for the whole drive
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
                if store.get_run(conn, run_id)["plan_version"] != pv:
                    outcome = {"stopped": "plan_changed", "plan_version": pv}
                    break
                ready_reused = _implement(root, conn, run_id, tasks, parallel, pv, retry)
                req = reviews.request_review(root, conn, run_id)
                if req.get("integration_prepared"):  # integrator glue: a headless integrator adds none
                    req = reviews.request_review(root, conn, run_id)
                if req["state"] != "reviewing":
                    run = store.get_run(conn, run_id)
                    if req.get("reason") == "checks_not_passed" and any(  # failed checks the lead can fix, capped
                            (n := reviews.checks_fixes_owed(conn, root, run, t)) is not None
                            and n <= reviews._limits(conn, run_id, plan)[0]
                            and reviews.lead_slot_status(root, conn, run, t)["status"] == "owed" for t in tasks):
                        continue  # progress: the next pass makes a lead call (a missing tool or empty check list never loops)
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
