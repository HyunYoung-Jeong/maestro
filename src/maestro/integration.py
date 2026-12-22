"""Mode C (`parallel`, spec §4.3) and delegation records (§4.2).

Mode C. Each lead works in its own task worktree and fixes its candidate with `flow ready ID --task T`:
the runtime checks the actual Git changes (out-of-scope paths, new or uncommitted files are
returned and nothing is fixed), freezes the candidate and runs the registered checks on a checkout
of it. The result is a ready record keyed by (task, candidate, checks config): the same input reuses
the same record and never re-runs the checks, so passing work of the other team is reused.

`flow review ID` (the integrator's step) needs a current ready record for every task: the task
worktree must still be exactly the ready commit (else `stale_ready`). The runtime merges the ready
commits into the run-owned integration worktree `.maestro/worktrees/<run>/integration` (a merge
conflict goes back to the owners of the conflicting paths), then verifies the result path by path:
every task path equals that task's ready candidate (the integrator never overwrites another team),
integrator additions stay inside `integration.owned_paths`, and every changed path has an author and
a counterpart reviewer. The integrated commit is frozen as task `integration`, validated, and each
required slot reviews its scope of it (the integrator's additions belong to the integrator's own
task scope, so the counterpart reviews them). Completion needs every response, a passed validation
and inputs that are still each task's latest ready candidate.

Delegations. `delegate()` records a worker task (`delegations/<W-n>.json`): its parent, lead, reason,
inputs, owned paths (inside the parent's, never more), allowed actions and expected output. A
write delegation gets its own worktree from the parent's HEAD (`worker_base_sha`). `worker_check()`
checks the worker's actual Git changes against its own owned paths; a held worker patch merged
into the parent blocks the parent's ready/review. The spec names no CLI for these (library only).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import MaestroError
from . import data as data_registry
from . import review_routing, reviews, store, workspace
from .artifacts import canonical_json, pretty_json, sha256
from .context import git
from .spec import _check_path

INTEGRATION = "integration"
READY_STATES = ("implementing", "validating")
FLOW = reviews.FLOW
W_ID = re.compile(r"^W-[1-9][0-9]*$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ready_records (
  run_id TEXT NOT NULL,
  plan_version INTEGER NOT NULL,
  task_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL,
  checks_sha256 TEXT NOT NULL,        -- the registered check commands the evidence came from
  candidate_sha TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ready','not_ready')),
  result TEXT NOT NULL,               -- json {checks, missing_evidence}
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, plan_version, task_id, candidate_id, checks_sha256)
);
CREATE TABLE IF NOT EXISTS delegations (
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,              -- W-n
  parent_task_id TEXT NOT NULL,
  plan_version INTEGER NOT NULL,
  lead TEXT NOT NULL,
  owned_paths TEXT NOT NULL,          -- json; [] = read-only, no workspace
  worker_base_sha TEXT,
  workspace TEXT,
  path TEXT NOT NULL,                 -- delegations/<W-n>.json
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, task_id)
);
CREATE TABLE IF NOT EXISTS branch_tips (  -- worker evidence: what each task branch held when observed
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  tip TEXT NOT NULL,
  seq INTEGER NOT NULL,               -- observation (snapshot) number: tips recorded together share it
  PRIMARY KEY (run_id, task_id, tip)  -- the first observation of a tip is kept
);
CREATE TABLE IF NOT EXISTS worker_checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  candidate_sha TEXT NOT NULL,
  ok INTEGER NOT NULL,
  result TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


def _wt(root: Path, run_id: str, task_id: str) -> Path:
    return root / ".maestro" / "worktrees" / run_id / task_id


def _head(wt: Path) -> str:
    return git(wt, "rev-parse", "HEAD").strip()


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b],
                          capture_output=True).returncode == 0


def _entry(repo: Path, rev: str, path: str) -> str | None:
    """`<mode> <type> <oid>` of `path` at `rev` (None if absent): the file mode counts as much as
    the bytes, so an executable bit or a symlink with the same target bytes is a different entry."""
    out = git(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", rev, "--", path)
    recs = [r.split("\t", 1) for r in out.split("\0") if r]
    return next((meta for meta, p in recs if p == path), None)


def _task(plan: dict, task_id: str) -> dict:
    t = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
    if t is None:
        raise MaestroError(f"task {task_id!r} is not in the plan", code="unknown_task")
    return t


def _root_of(conn) -> Path:
    db = next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")
    return Path(db).parent.parent


def checks_snapshot(root: Path, plan: dict) -> tuple[dict, str]:
    """({check id: config entry} for the plan's checks, its sha256): read once, so the checks that
    run are exactly the config whose hash is recorded."""
    cfg = reviews.config(root).get("checks", {})
    # a TOML date or time is no JSON: as text, so the check's own validation refuses it (not_run)
    snap = json.loads(json.dumps({c: cfg.get(c) for c in plan["integration"]["checks"]}, default=str))
    if any(isinstance(e, dict) and "data" in e for e in snap.values()):  # ADR-0025: the frozen data hashes
        frozen = data_registry.frozen(root, plan["run_id"], plan["plan_version"])
        snap = {c: {**e, "data_frozen": {i: frozen.get(i) for i in e["data"] if isinstance(i, str)}
                    if isinstance(e["data"], list) else {}}
                if isinstance(e, dict) and "data" in e else e for c, e in snap.items()}
    return snap, sha256(canonical_json(snap))


def checks_sha(root: Path, plan: dict) -> str:
    return checks_snapshot(root, plan)[1]


def _compute_approved_for(conn, run_id: str, checks: list[dict]) -> bool:
    """The record waited only for compute approval (ADR-0026), and the run has it now."""
    waiting = [c for c in checks if c.get("status") != "passed"]
    return bool(waiting) and all(c.get("reason") == "compute_budget" for c in waiting) \
        and reviews.compute_approved(conn, run_id)


def _retry_decided_after(conn, run_id: str, task_id: str, candidate_id: str) -> bool:
    """A person answered `retry` (option template) after this candidate's last task_ready event."""
    seqs = [e["seq"] for e in conn.execute("SELECT seq, payload FROM events WHERE run_id=? AND type='task_ready'",
                                           (run_id,)) if (lambda p: p.get("task_id") == task_id
                                                          and p.get("candidate_id") == candidate_id)(json.loads(e["payload"]))]
    after = max(seqs or [0])
    if conn.execute("SELECT 1 FROM events WHERE run_id=? AND type='run_decision_recorded' AND seq>? AND"
                    " json_extract(payload, '$.path') LIKE 'decisions/run-%'", (run_id, after)).fetchone():
        return True  # a person resolved the park with a decision file (`flow decide --file`): retry, as above
    for q in conn.execute("SELECT q.options, d.choice, d.question_id FROM questions q JOIN question_decisions d"
                          " USING (run_id, question_id) WHERE q.run_id=?", (run_id,)):
        opt = next((o for o in json.loads(q["options"]) if o["id"] == q["choice"]), None) or {}
        if opt.get("template") == "retry" and any(
                json.loads(e["payload"]).get("question_id") == q["question_id"] for e in conn.execute(
                    "SELECT payload FROM events WHERE run_id=? AND type='question_answered' AND seq>?", (run_id, after))):
            return True
    return False


def _ready_row(conn, run_id, pv, task_id, candidate_id, ck):
    return conn.execute("SELECT * FROM ready_records WHERE run_id=? AND plan_version=? AND task_id=? AND"
                        " candidate_id=? AND checks_sha256=?", (run_id, pv, task_id, candidate_id, ck)).fetchone()


# --- flow ready (mode C) -----------------------------------------------------------------------

def ready(root: Path, conn, run_id: str, task_id: str, plan_version: int | None = None) -> dict:
    """`flow ready ID --task TASK` in mode C. Returns the ready record; raises with the paths for
    out-of-scope or uncommitted changes, and `missing_evidence` (record kept) when a check did not pass.
    Refused while an open question blocks the task (a new candidate would make its answer stale), and,
    with a pinned `plan_version`, once another plan version replaced it (`plan_changed`)."""
    reviews.refuse_other_candidate(root, conn, run_id)
    run = store.get_run(conn, run_id)
    if plan_version is not None and run["plan_version"] != plan_version:
        raise MaestroError(f"plan v{run['plan_version']} replaced v{plan_version}", code="plan_changed")
    if run["state"] not in READY_STATES:  # validating too: inputs that went stale mid-validation can be refreshed
        raise MaestroError(f"ready needs an implementing run (state {run['state']})", code="invalid_state",
                           state=run["state"], next_command=reviews.next_command(conn, run_id))
    pv = run["plan_version"]
    plan = reviews.plan_of(conn, root, run)
    task = _task(plan, task_id)
    wt = _wt(root, run_id, task_id)
    if not wt.is_dir():
        raise MaestroError("the task has no worktree yet", code="no_worktree",
                           next_command=f"{FLOW} context {run_id} --task {task_id}")
    check_delegations(root, conn, run_id, task_id, wt)
    rd = reviews._run_dir(root, run_id)
    # out-of-scope, new and uncommitted changes -> candidate_not_ready with the paths; nothing fixed
    frozen = workspace.freeze_candidate(root, rd, run_id, task_id, run["base_sha"], wt, task["owned_paths"],
                                        plan_version=pv)
    cand = frozen["candidate"]
    reviews.refuse_other_candidate(root, conn, run_id, cand)  # a commit that landed since: never recorded or checked
    checks_cfg, ck = checks_snapshot(root, plan)

    def still_current():  # inside each writing tx
        cur = store.get_run(conn, run_id)
        if cur["state"] not in READY_STATES or cur["plan_version"] != pv:
            raise MaestroError("run changed concurrently; retry", code="plan_changed" if plan_version is not None
                               and cur["plan_version"] != pv else "version_conflict")
    with store.tx(conn):
        still_current()
        if qs := reviews.task_blockers(conn, run_id, task_id):
            raise MaestroError(f"open questions block {task_id}: answer them before it is readied",
                               code="waiting_for_question", questions=qs, tasks=[task_id])
        if reviews.record_candidate(conn, run_id, pv, task_id, run["base_sha"], frozen):
            store.append_event(conn, run_id, "candidate_ready", {"task_id": task_id, "candidate_id": cand["candidate_id"],
                                                                 "candidate_sha": cand["candidate_sha"]})
    row, reused = _ready_row(conn, run_id, pv, task_id, cand["candidate_id"], ck), True
    if row is not None and (not reviews.data_unchanged(root, checks_cfg) or row["status"] == "not_ready"
                            and not reviews._fixable(json.loads(row["result"])["checks"])
                            and (_retry_decided_after(conn, run_id, task_id, cand["candidate_id"])
                                 or _compute_approved_for(conn, run_id, json.loads(row["result"])["checks"]))):
        # the check could not run (tool missing...) and a person chose `retry` since, or its registered data
        # moved since the record (ADR-0025): run it again (a plain retry without that decision reuses the
        # record). Its validation row stays as history.
        with store.tx(conn):
            conn.execute("DELETE FROM ready_records WHERE run_id=? AND plan_version=? AND task_id=? AND candidate_id=?"
                         " AND checks_sha256=?", (run_id, pv, task_id, cand["candidate_id"], ck))
        row = None
    if row is None:  # the task's own validation (spec 4.3 step 2), on a checkout of the frozen commit
        tree = reviews._checkout(root, run_id, cand)
        try:
            checks = reviews._run_checks(root, run_id, cand, plan["integration"]["checks"], tree, checks_cfg,
                                         reviews.compute_approved(conn, run_id))
        finally:
            reviews._discard(root, tree)
        missing = [{k: c.get(k) for k in ("check", "status", "reason")} for c in checks if c["status"] != "passed"]
        status = "not_ready" if missing else "ready"
        with store.tx(conn):
            still_current()  # e.g. an overlapping ready parked the run: a late result must not end its recovery
            # a commit of any task during the checks: this result would end the recovery and let that commit in
            held = reviews.hold_recovery(root, conn, run_id)
            # ponytail: concurrent first calls both run the checks; only the first record is kept
            if not held and conn.execute(
                    "INSERT OR IGNORE INTO ready_records VALUES (?,?,?,?,?,?,?,?,?)",
                    (run_id, pv, task_id, cand["candidate_id"], ck, cand["candidate_sha"], status,
                     json.dumps({"checks": checks, "missing_evidence": missing}), store.now())).rowcount:
                reused = False
                conn.execute("INSERT INTO validations (run_id, candidate_id, passed, results, created_at,"
                             " checks_sha256) VALUES (?,?,?,?,?,?)", (run_id, cand["candidate_id"], int(not missing),
                                                                      json.dumps(checks), store.now(), ck))
                store.append_event(conn, run_id, "task_ready",
                                   {"task_id": task_id, "candidate_id": cand["candidate_id"],
                                    "candidate_sha": cand["candidate_sha"], "status": status,
                                    "missing_evidence": missing})
            row = _ready_row(conn, run_id, pv, task_id, cand["candidate_id"], ck)
        reviews.refuse_held(held)
    result = json.loads(row["result"])
    out = {"run_id": run_id, "task_id": task_id, "candidate_id": row["candidate_id"],
           "candidate_sha": row["candidate_sha"], "status": row["status"], "reused": reused,
           "checks": result["checks"], "missing_evidence": result["missing_evidence"], "files": frozen["files"]}
    if row["status"] != "ready":
        raise MaestroError(f"task {task_id} is not ready: evidence missing", code="missing_evidence",
                           **{k: v for k, v in out.items() if k != "files"})
    return {**out, "next_command": next_command(conn, run_id) or f"{FLOW} review {run_id}"}


# --- integration -------------------------------------------------------------------------------

def _wt_state(wt: Path) -> tuple[str, list] | None:
    """(HEAD, uncommitted changes) of a worktree; None if it is missing or unreadable."""
    if not wt.is_dir():
        return None
    try:
        return _head(wt), workspace.uncommitted(wt)
    except MaestroError:
        return None


def _input_problems(root: Path, conn, run, plan, ck: str | None = None) -> tuple[dict, list]:
    """({task_id: ready row}, problems): each task's latest candidate has a ready record under the
    checks config `ck` (default: the current one), and its worktree is still exactly that commit,
    clean. A missing or unreadable worktree is a problem (`worktree_missing`), never a git error."""
    ck, inputs, problems = ck or checks_sha(root, plan), {}, []
    for t in plan["tasks"]:
        tid = t["task_id"]
        latest = reviews.latest_candidate(conn, run["run_id"], run["plan_version"], tid)
        row = latest and _ready_row(conn, run["run_id"], run["plan_version"], tid, latest["candidate_id"], ck)
        if row is None:
            problems.append({"task_id": tid, "reason": "not_ready"})
            continue
        if row["status"] != "ready":
            problems.append({"task_id": tid, "reason": "missing_evidence",
                             "missing_evidence": json.loads(row["result"])["missing_evidence"]})
            continue
        state = _wt_state(_wt(root, run["run_id"], tid))
        if state is None:
            problems.append({"task_id": tid, "reason": "worktree_missing"})
            continue
        head, pending = state
        if head != row["candidate_sha"] or pending:  # changed after ready: that record no longer applies
            problems.append({"task_id": tid, "reason": "stale_ready", "ready_sha": row["candidate_sha"],
                             "head": head, "uncommitted": sorted({c["path"] for c in pending})})
            continue
        inputs[tid] = row
    return inputs, problems


def _ready_inputs(root: Path, conn, run, plan, ck: str) -> dict:
    """{task_id: ready row} for every task, or tasks_not_ready listing what each task lacks."""
    inputs, problems = _input_problems(root, conn, run, plan, ck)
    if problems:
        raise MaestroError("every task needs a current `flow ready` before integration", code="tasks_not_ready",
                           tasks=problems, next_command=f"{FLOW} ready {run['run_id']} --task {problems[0]['task_id']}")
    return inputs


def _record_rel(plan_version: int, candidate_id: str, ck: str) -> str:
    """Keyed by the checks config too: the same integration commit validated under changed checks
    gets a record of its own, never a conflict with the earlier one."""
    return f"integration/v{plan_version}/{candidate_id}/{ck}.json"


def _record(conn, root: Path, run, integ, ck: str) -> dict:
    """The integration record of `integ` under checks `ck`; else any record of it (whose other
    checks hash then shows as checks_changed); none at all is artifact_missing."""
    rel = _record_rel(run["plan_version"], integ["candidate_id"], ck)
    if store.artifact_sha(conn, run["run_id"], rel) is None:
        other = conn.execute("SELECT path FROM artifacts WHERE run_id=? AND path LIKE ? ORDER BY rowid DESC LIMIT 1",
                             (run["run_id"], _record_rel(run["plan_version"], integ["candidate_id"], "%"))).fetchone()
        rel = other["path"] if other else rel
    rec = store.read_frozen(conn, run["run_id"], reviews._run_dir(root, run["run_id"]), rel)
    rec = rec and json.loads(rec)
    if not rec or "checks_sha256" not in rec:  # pre-alpha: no migration of older records
        raise MaestroError(f"integration record {rel} is missing, changed, or was written by an older runtime "
                           "(unversioned, no checks hash); recreate the run", code="artifact_missing", path=rel)
    return rec


def current_problems(root: Path, conn, run, plan, integ) -> list[dict]:
    """Why the integrated candidate `integ` is no longer current ([] if it is): it was validated
    under the current checks config; every task input is still its task's latest ready candidate
    (same config, worktree HEAD equal and clean); the integration worktree is on its own branch,
    whose tip is exactly `integ`, clean. Checked inside the writing transactions of review
    scheduling and again before completion."""
    if integ is None:
        return [{"reason": "no integrated candidate"}]
    ck = checks_sha(root, plan)
    rec = _record(conn, root, run, integ, ck)
    inputs, problems = _input_problems(root, conn, run, plan, ck)
    if rec["checks_sha256"] != ck:
        problems.append({"reason": "checks_changed", "validated_under": rec["checks_sha256"], "current": ck})
    for tid, inp in rec["inputs"].items():
        if tid in inputs and inputs[tid]["candidate_id"] != inp["candidate_id"]:
            problems.append({"task_id": tid, "reason": "input_replaced", "reviewed": inp["candidate_id"],
                             "latest": inputs[tid]["candidate_id"]})
    return problems + _integration_moved(root, run, integ)


def inputs_of(root: Path, conn, run, integ) -> dict:
    """{task_id: {candidate_id, candidate_sha}} the integrated candidate `integ` was made of."""
    return _record(conn, root, run, integ, checks_sha(root, reviews.plan_of(conn, root, run)))["inputs"]


def moved(root: Path, conn, run, integ) -> list[dict]:
    """How the worktrees no longer hold the integrated candidate `integ` and the inputs it was made of, whatever
    the checks config and the ready records say now ([]: they do)."""
    out = []
    for tid, inp in inputs_of(root, conn, run, integ).items():
        state = _wt_state(_wt(root, run["run_id"], tid))
        if state is None or state[0] != inp["candidate_sha"] or state[1]:
            out.append({"task_id": tid, "reason": "worktree_missing" if state is None else "input_changed",
                        "reviewed_sha": inp["candidate_sha"], "head": state and state[0]})
    return out + _integration_moved(root, run, integ)


def _integration_moved(root: Path, run, integ) -> list[dict]:
    """The integration worktree is on its own branch, whose tip is exactly `integ`, clean; else what differs."""
    problems = []
    iwt = _wt(root, run["run_id"], INTEGRATION)
    state, branch = _wt_state(iwt), f"refs/heads/maestro/{run['run_id']}/{INTEGRATION}"
    if state is None:
        problems.append({"task_id": INTEGRATION, "reason": "worktree_missing"})
        return problems
    head, pending = state
    on = subprocess.run(["git", "-C", str(iwt), "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True)
    tip = subprocess.run(["git", "-C", str(iwt), "rev-parse", "--verify", "-q", f"{branch}^{{commit}}"],
                         capture_output=True, text=True)
    if on.stdout.strip() != branch or tip.stdout.strip() != integ["candidate_sha"] \
            or head != integ["candidate_sha"] or pending:
        problems.append({"task_id": INTEGRATION, "reason": "integration_changed", "reviewed_sha": integ["candidate_sha"],
                         "head": head, "checked_out": on.stdout.strip() or None, "branch_tip": tip.stdout.strip() or None,
                         "uncommitted": sorted({c["path"] for c in pending})})
    return problems


def _owner_of(plan: dict, path: str) -> str | None:
    t = next((t["task_id"] for t in plan["tasks"] if workspace.in_scope(path, t["owned_paths"])), None)
    if t is None and workspace.in_scope(path, plan["integration"]["owned_paths"]):
        return INTEGRATION
    return t


def _superseded_merges(conn, run_id: str, iwt: Path, base: str, inputs: dict) -> list[dict]:
    """Inputs merged earlier that the task's current ready commit no longer contains (the task was
    rewound or rewritten): merging on top would keep their content, so the integration is rebuilt."""
    sha_task = {r["candidate_sha"]: r["task_id"] for r in
                conn.execute("SELECT task_id, candidate_sha FROM candidates WHERE run_id=?", (run_id,))}
    out = []
    for line in git(iwt, "rev-list", "--merges", "--parents", f"{base}..HEAD").splitlines():
        for p in line.split()[2:]:
            tid = sha_task.get(p)
            if tid in inputs and not _is_ancestor(iwt, p, inputs[tid]["candidate_sha"]):
                out.append({"task_id": tid, "merged": p, "ready": inputs[tid]["candidate_sha"]})
    return out


def _merge(root: Path, conn, run_id: str, plan: dict, iwt: Path, inputs: dict, base: str) -> list[str]:
    """Merge each ready commit not yet in the integration worktree (runtime identity). Returns the
    tasks merged now. If an earlier merged input is no longer in its task's ready commit, the
    integration branch is first rebuilt from base (it is clean here: additions were committed), the
    integrator's additions re-applied first as one commit (integration_rebuild_conflict if they no
    longer apply: then nothing changes); the old HEAD is in the event."""
    if superseded := _superseded_merges(conn, run_id, iwt, base, inputs):
        old = _head(iwt)
        added = sorted(c["path"] for c in workspace._diff_changes(iwt, base, old) if _owner_of(plan, c["path"]) == INTEGRATION)
        patch = subprocess.run(["git", "-C", str(iwt), "--literal-pathspecs", "diff", "--binary", "--full-index",
                                "--no-ext-diff", "--no-textconv", base, old, "--", *added],
                               capture_output=True, check=True).stdout if added else b""
        git(iwt, "reset", "-q", "--hard", base)
        carried = None
        if patch:  # the integrator's committed additions are carried forward as one runtime commit, never dropped
            proc = subprocess.run(["git", "-C", str(iwt), "apply", "--whitespace=nowarn", "-"], input=patch,
                                  capture_output=True)
            if proc.returncode:
                git(iwt, "reset", "-q", "--hard", old)  # back to where the integrator left it
                raise MaestroError("the integration must be rebuilt, but the integrator's additions "
                                   f"{added} no longer apply; nothing changed", code="integration_rebuild_conflict",
                                   paths=added, old_head=old, superseded=superseded,
                                   detail=proc.stderr.decode("utf-8", "replace")[-1000:])
            carried = reviews.commit_exact(iwt, added, plan["integration"]["owned_paths"],
                                           "maestro: integration additions (carried over a rebuild)")
        with store.tx(conn):
            store.append_event(conn, run_id, "integration_rebuilt", {"old_head": old, "superseded": superseded,
                                                                     "carried_additions": added, "carried_commit": carried})
    merged = []
    for tid, row in sorted(inputs.items()):
        if _is_ancestor(iwt, row["candidate_sha"], "HEAD"):
            continue
        proc = subprocess.run(["git", "-C", str(iwt), "merge", "--no-ff", "--no-edit", "-m",
                               f"maestro: integrate {tid} {row['candidate_sha']}", row["candidate_sha"]],
                              capture_output=True, text=True, env={**os.environ, **reviews.RUNTIME_AUTHOR})
        if proc.returncode == 0:
            merged.append(tid)
            continue
        paths = sorted(p for p in git(iwt, "diff", "--name-only", "-z", "--diff-filter=U").split("\0") if p)
        subprocess.run(["git", "-C", str(iwt), "merge", "--abort"], capture_output=True)
        # a file/directory conflict shows the file side as `path~HEAD`: its owner is the original path's
        owners = {p: _owner_of(plan, p) or _owner_of(plan, re.sub(r"~[^/]*$", "", p)) for p in paths}
        with store.tx(conn):
            store.append_event(conn, run_id, "integration_conflict", {"task_id": tid, "paths": paths, "owners": owners})
        fix = next((o for o in owners.values() if o and o != INTEGRATION), tid)
        raise MaestroError(f"merging {tid} into the integration worktree conflicts on {paths or 'the tree'}; "
                           "the owners fix their candidates", code="integration_conflict", task_id=tid,
                           paths=paths, owners=owners, next_command=f"{FLOW} ready {run_id} --task {fix}")
    return merged


def _commit_additions(conn, run_id: str, plan: dict, iwt: Path) -> list[str]:
    """The integrator edits files; the runtime commits them only inside integration.owned_paths,
    through a temporary index holding exactly those literal paths (reviews.commit_exact)."""
    pending = workspace.uncommitted(iwt)
    if not pending:
        return []
    paths = sorted({c["path"] for c in pending})
    if bad := [p for p in paths if not workspace.in_scope(p, plan["integration"]["owned_paths"])]:
        raise MaestroError("integration changes outside integration.owned_paths; nothing committed",
                           code="integration_scope_violation", paths=bad,
                           owned_paths=plan["integration"]["owned_paths"])
    reviews.commit_exact(iwt, paths, plan["integration"]["owned_paths"], "maestro: integration additions")
    with store.tx(conn):
        store.append_event(conn, run_id, "integration_additions_committed", {"paths": paths})
    return paths


def _verify(iwt: Path, base: str, plan: dict, inputs: dict, head: str) -> tuple[list, dict]:
    """Path by path at `head`: (problems, coverage {path: {scope, author, reviewers}}). A task path
    must be the same entry (mode and object) as in that task's ready candidate."""
    problems, coverage = [], {}
    owner_of_task = {t["task_id"]: t["owner"] for t in plan["tasks"]}
    integ_task = next(t["task_id"] for t in plan["tasks"] if t["owner"] == plan["integration"]["owner"])
    slots = review_routing.required_slots(plan)
    for c in workspace._diff_changes(iwt, base, head):
        p, o = c["path"], _owner_of(plan, c["path"])
        if c.get("gitlink"):
            problems.append({"path": p, "reason": "gitlink (submodule) change; not allowed"})
        if o is None:
            problems.append({"path": p, "reason": "outside every owned scope"})
            continue
        if o != INTEGRATION and _entry(iwt, head, p) != _entry(iwt, inputs[o]["candidate_sha"], p):
            problems.append({"path": p, "task_id": o, "reason": f"differs from the ready candidate of {o}; "
                                                                 "only its owner may change it"})
        scope = integ_task if o == INTEGRATION else o
        author = owner_of_task[scope]
        reviewers = sorted({s["reviewer"] for s in slots if s["scope_id"] == scope and s["reviewer"] != author})
        coverage[p] = {"scope": scope, "author": author, "reviewers": reviewers,
                       **({"integrator_addition": True} if o == INTEGRATION else {})}
        if not reviewers:
            problems.append({"path": p, "reason": "no counterpart reviewer for this path"})
    for tid, row in inputs.items():
        for c in workspace._diff_changes(iwt, base, row["candidate_sha"]):
            if _entry(iwt, head, c["path"]) != _entry(iwt, row["candidate_sha"], c["path"]):
                problems.append({"path": c["path"], "task_id": tid, "reason": "input change missing from integration"})
    return [dict(t) for t in {tuple(sorted(x.items())) for x in problems}], coverage


def request_review(root: Path, conn, run_id: str) -> dict:
    """`flow review ID` in mode C: integrate the ready candidates, validate, start the cross review."""
    run = store.get_run(conn, run_id)
    versions = (run["plan_version"], run["brief_version"])
    plan = reviews.plan_of(conn, root, run)
    current = reviews.round_jobs(conn, run_id, versions[0])
    if run["state"] not in ("implementing", "validating"):
        if current:  # same request -> the jobs already started
            return reviews._jobs_out(run_id, run["state"], current, existing=True)
        raise MaestroError(f"review needs an implementing run (state {run['state']})", code="invalid_state",
                           state=run["state"], next_command=reviews.next_command(conn, run_id))
    if held := reviews.hold_recovery(root, conn, run_id):
        return held
    slots = review_routing.required_slots(plan)
    reviews._check_roles(conn, root, run, [f"{s['reviewer']}_reviewer" for s in slots])
    checks_cfg, ck = checks_snapshot(root, plan)
    inputs = _ready_inputs(root, conn, run, plan, ck)
    iwt = Path(workspace.create_worktree(root, run_id, INTEGRATION, run["base_sha"])["path"])
    _commit_additions(conn, run_id, plan, iwt)
    merged = _merge(root, conn, run_id, plan, iwt, inputs, run["base_sha"])
    if merged and plan["integration"]["owned_paths"]:
        # spec 4.3 step 3: inputs first, then the integrator may add glue code; the next request verifies
        with store.tx(conn):
            store.append_event(conn, run_id, "integration_prepared", {"merged": merged, "worktree": str(iwt)})
        return {"run_id": run_id, "state": run["state"], "job_id": None, "integration_prepared": True,
                "merged": merged, "integration_worktree": str(iwt),
                "note": f"inputs merged; add integration code only under {plan['integration']['owned_paths']}, "
                        "then request the review again",
                "next_command": f"{FLOW} review {run_id}"}
    verified = _head(iwt)
    problems, coverage = _verify(iwt, run["base_sha"], plan, inputs, verified)
    if problems:
        raise MaestroError("the integrated tree does not match its ready inputs and scopes", code="integration_mismatch",
                           problems=problems)
    owned = sorted({p for t in plan["tasks"] for p in t["owned_paths"]} | set(plan["integration"]["owned_paths"]))
    rd = reviews._run_dir(root, run_id)
    frozen = workspace.freeze_candidate(root, rd, run_id, INTEGRATION, run["base_sha"], iwt, owned,
                                        plan_version=versions[0])
    cand = frozen["candidate"]
    if cand["candidate_sha"] != verified:
        raise MaestroError("the integration worktree changed during verification; nothing frozen, retry",
                           code="version_conflict", verified=verified, head=cand["candidate_sha"])
    if held := reviews.hold_recovery(root, conn, run_id, cand):
        return held
    record = {"schema_version": 1, "run_id": run_id, "plan_version": versions[0], "candidate_id": cand["candidate_id"],
              "candidate_sha": cand["candidate_sha"], "base_sha": run["base_sha"], "checks_sha256": ck,
              "inputs": {t: {"candidate_id": r["candidate_id"], "candidate_sha": r["candidate_sha"]}
                         for t, r in sorted(inputs.items())}, "coverage": coverage}

    def guard(integ=None):  # inside each writing tx: inputs and the integration HEAD unchanged
        integ = integ or reviews.latest_candidate(conn, run_id, versions[0], INTEGRATION)
        if problems := current_problems(root, conn, store.get_run(conn, run_id), plan, integ):
            raise MaestroError("ready inputs or the integration worktree changed; retry the review",
                               code="tasks_not_ready", tasks=problems,
                               next_command=f"{FLOW} review {run_id}")

    with store.tx(conn):
        cur = reviews._pinned(conn, run_id, versions, ("implementing", "validating"))
        store.freeze(conn, run_id, rd, _record_rel(versions[0], cand["candidate_id"], ck), pretty_json(record))
        reviews.record_candidate(conn, run_id, versions[0], INTEGRATION, run["base_sha"], frozen)
        guard()
        if cur["state"] == "implementing":
            store.apply_transition(conn, run_id, "candidates_submitted",
                                   {"task_id": INTEGRATION, "candidate_id": cand["candidate_id"],
                                    "candidate_sha": cand["candidate_sha"], "inputs": record["inputs"]})
    tree = reviews._checkout(root, run_id, cand)
    try:
        return reviews._validate_and_schedule(root, conn, run, versions, plan, slots, cand, tree, guard=guard,
                                              checks_cfg=checks_cfg)
    finally:
        reviews._discard(root, tree)


def next_command(conn, run_id: str) -> str | None:
    """Mode C while implementing: the first task without a worktree or a current ready record."""
    run = store.get_run(conn, run_id)
    if run["plan_version"] is None:
        return None
    root = _root_of(conn)
    plan = reviews.plan_of(conn, root, run)
    if plan["mode"] != "parallel":
        return None
    ck = checks_sha(root, plan)
    for t in plan["tasks"]:
        if not _wt(root, run_id, t["task_id"]).is_dir():
            return f"{FLOW} context {run_id} --task {t['task_id']}"
        latest = reviews.latest_candidate(conn, run_id, run["plan_version"], t["task_id"])
        row = latest and _ready_row(conn, run_id, run["plan_version"], t["task_id"], latest["candidate_id"], ck)
        if row is None or row["status"] != "ready":
            return f"{FLOW} ready {run_id} --task {t['task_id']}"
    return None


def status(conn, root: Path, run) -> dict | None:
    """Per-task ready state and the latest integrated candidate (mode C only)."""
    if run["plan_version"] is None:
        return None
    plan = reviews.plan_of(conn, root, run)
    if plan["mode"] != "parallel":
        return None
    ck, tasks = checks_sha(root, plan), []
    for t in plan["tasks"]:
        latest = reviews.latest_candidate(conn, run["run_id"], run["plan_version"], t["task_id"])
        row = latest and _ready_row(conn, run["run_id"], run["plan_version"], t["task_id"], latest["candidate_id"], ck)
        tasks.append({"task_id": t["task_id"], "owner": t["owner"],
                      "worktree": _wt(root, run["run_id"], t["task_id"]).is_dir(),
                      "candidate_id": latest and latest["candidate_id"], "ready": row and row["status"]})
    integ = reviews.latest_candidate(conn, run["run_id"], run["plan_version"], INTEGRATION)
    return {"integration_owner": plan["integration"]["owner"], "tasks": tasks,
            "integration": integ and {"candidate_id": integ["candidate_id"], "candidate_sha": integ["candidate_sha"],
                                      "inputs_current": not current_problems(root, conn, run, plan, integ)}}


# --- delegations -------------------------------------------------------------------------------

DELEGATION_KEYS = ("task_id", "parent_task_id", "lead", "role", "model", "reason", "inputs", "owned_paths",
                   "allowed_actions", "expected_output", "criteria")


def _bad(msg: str, **details):
    raise MaestroError(f"delegation: {msg}", code="invalid_delegation", **details)


def _validate_delegation(doc) -> dict:
    if not isinstance(doc, dict):
        _bad("must be a JSON object")
    if unknown := sorted(set(doc) - set(DELEGATION_KEYS) - {"session_id"}):
        _bad(f"unknown keys {unknown}")
    if missing := [k for k in DELEGATION_KEYS if k not in doc]:
        _bad(f"missing keys {missing}")
    for k in ("task_id", "parent_task_id", "lead", "role", "model", "reason", "expected_output"):
        if not isinstance(doc[k], str) or not doc[k].strip():
            _bad(f"{k} must be a non-empty string")
    for k in ("inputs", "owned_paths", "allowed_actions", "criteria"):
        if not isinstance(doc[k], list) or not all(isinstance(x, str) and x for x in doc[k]):
            _bad(f"{k} must be a list of non-empty strings")
    if not W_ID.match(doc["task_id"]):
        _bad(f"task_id {doc['task_id']!r} must look like W-1")
    if doc["lead"] not in ("claude", "codex"):
        _bad("lead must be claude or codex")
    for p in doc["owned_paths"]:
        try:
            _check_path(p)
        except MaestroError as e:
            _bad(str(e))
    return doc


def delegate(root: Path, conn, run_id: str, doc) -> dict:
    """Record a delegation (spec 4.2). A child's owned paths must lie inside its parent's."""
    doc = _validate_delegation(doc)
    run = store.get_run(conn, run_id)
    plan = reviews.plan_of(conn, root, run)
    parent_id = doc["parent_task_id"]
    parent = next((t for t in plan["tasks"] if t["task_id"] == parent_id), None)
    if parent is not None:
        p_lead, p_paths, p_criteria, p_wt = parent["owner"], parent["owned_paths"], parent["criteria"], _wt(root, run_id, parent_id)
    else:
        row = conn.execute("SELECT * FROM delegations WHERE run_id=? AND task_id=?", (run_id, parent_id)).fetchone()
        if row is None:
            _bad(f"unknown parent task {parent_id!r}")
        if row["plan_version"] != run["plan_version"]:  # its ownership came from a superseded plan
            _bad(f"parent {parent_id} was delegated under plan v{row['plan_version']}, not the current "
                 f"v{run['plan_version']}", parent_plan_version=row["plan_version"])
        prec = reviews._frozen_json(conn, root, run_id, row["path"])
        p_lead, p_paths, p_criteria = row["lead"], json.loads(row["owned_paths"]), prec["criteria"]
        p_wt = Path(row["workspace"]) if row["workspace"] else None
    if doc["lead"] != p_lead:
        _bad(f"lead {doc['lead']} does not own parent {parent_id} ({p_lead})")
    if extra := sorted(set(doc["criteria"]) - set(p_criteria)):
        _bad(f"criteria {extra} are not the parent's")
    if outside := [p for p in doc["owned_paths"] if not workspace.in_scope(p, p_paths)]:
        _bad(f"owned paths {outside} are outside the parent's scope {p_paths}", outside=outside, parent_paths=p_paths)
    existing = conn.execute("SELECT * FROM delegations WHERE run_id=? AND task_id=?", (run_id, doc["task_id"])).fetchone()
    if existing is not None:  # a retry with the same request returns the same record
        rec = reviews._frozen_json(conn, root, run_id, existing["path"])
        if {k: rec.get(k) for k in doc} != doc or rec["plan_version"] != run["plan_version"]:
            raise MaestroError(f"{doc['task_id']} is already delegated differently", code="delegation_conflict")
        return {**rec, "idempotent": True}
    base = None
    if doc["owned_paths"]:
        if p_wt is None or not p_wt.is_dir():
            _bad(f"parent {parent_id} has no worktree to branch the worker from")
        base = _head(p_wt)
    wt_path = str(_wt(root, run_id, doc["task_id"])) if base else None
    rel = f"delegations/{doc['task_id']}.json"
    rec = {"schema_version": 1, **doc, "run_id": run_id, "parent_run_id": run_id, "plan_version": run["plan_version"],
           "worker_base_sha": base, "workspace": wt_path}
    with store.tx(conn):
        if store.get_run(conn, run_id)["plan_version"] != run["plan_version"]:  # ownership checked against that plan
            raise MaestroError("the plan changed while delegating; retry under the current plan",
                               code="version_conflict", plan_version=run["plan_version"])
        store.freeze(conn, run_id, reviews._run_dir(root, run_id), rel, pretty_json(rec))
        conn.execute("INSERT INTO delegations VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (run_id, doc["task_id"], parent_id, run["plan_version"], doc["lead"],
                      json.dumps(doc["owned_paths"]), base, wt_path, rel, store.now()))
        store.append_event(conn, run_id, "delegation_registered",
                           {"task_id": doc["task_id"], "parent_task_id": parent_id, "lead": doc["lead"],
                            "owned_paths": doc["owned_paths"], "worker_base_sha": base, "path": rel})
    if base:
        workspace.create_worktree(root, run_id, doc["task_id"], base)
        _record_tips(root, conn, run_id)
    return {**rec, "idempotent": False}


def worker_check(root: Path, conn, run_id: str, task_id: str) -> dict:
    """The worker's actual Git changes (committed, staged, unstaged, untracked) against its own
    owned paths. Out-of-scope or uncommitted -> held (that worker only)."""
    row = conn.execute("SELECT * FROM delegations WHERE run_id=? AND task_id=?", (run_id, task_id)).fetchone()
    if row is None:
        raise MaestroError(f"no delegation {task_id!r}", code="unknown_task")
    if not row["workspace"]:
        raise MaestroError(f"{task_id} is read-only (no workspace)", code="read_only_delegation")
    if row["plan_version"] != store.get_run(conn, run_id)["plan_version"]:
        raise MaestroError(f"{task_id} was delegated under a superseded plan (v{row['plan_version']})",
                           code="delegation_superseded", plan_version=row["plan_version"])
    owned, wt = json.loads(row["owned_paths"]), Path(row["workspace"])
    _record_tips(root, conn, run_id)
    nested = []
    try:  # a nested worker merged into this one must have passed its own (narrower) check first
        check_delegations(root, conn, run_id, task_id, wt, nested_only=True)
    except MaestroError as e:
        if e.code != "delegation_held":
            raise
        nested = e.details["delegations"]
    check = workspace.scope_check(root, task_id, row["worker_base_sha"], owned, worktree=wt)
    # every commit on its own, not just the tip: a reverted out-of-scope commit stays out of scope
    commits, bad_commits = git(wt, "rev-list", "--reverse", f"{row['worker_base_sha']}..{check['candidate_sha']}").split(), []
    for c in commits:
        outside = [x["path"] for x in workspace._diff_changes(wt, git(wt, "rev-parse", f"{c}^1").strip(), c)
                   if x.get("gitlink") or not workspace.in_scope(x["path"], owned)]
        if outside:
            bad_commits.append({"commit": c, "paths": outside})
    held = not check["ok"] or bool(bad_commits) or bool(nested)
    out = {"task_id": task_id, "parent_task_id": row["parent_task_id"], "owned_paths": owned,
           "worker_base_sha": row["worker_base_sha"], "candidate_sha": check["candidate_sha"], "ok": not held,
           "held": held, "violations": check["violations"], "uncommitted": check["uncommitted"],
           "commits": [] if held else commits, "seen": commits, "bad_commits": bad_commits, "nested_held": nested}
    with store.tx(conn):
        conn.execute("INSERT INTO worker_checks (run_id, task_id, candidate_sha, ok, result, created_at) VALUES"
                     " (?,?,?,?,?,?)", (run_id, task_id, check["candidate_sha"], int(not held), json.dumps(out),
                                         store.now()))
        store.append_event(conn, run_id, "worker_scope_checked",
                           {"task_id": task_id, "parent_task_id": row["parent_task_id"], "held": held,
                            "paths": sorted({v["path"] for v in check["violations"] + check["uncommitted"]}
                                            | {p for b in bad_commits for p in b["paths"]}),
                            "nested_held": [n["task_id"] for n in nested]})
    return out


def _record_tips(root: Path, conn, run_id: str) -> None:
    """One observation: the tip of every task and worker branch of the run (not the runtime's
    integration branch), recorded in the DB at each delegation, worker check and delegation check,
    so worker evidence never depends on reflogs."""
    if conn.execute("SELECT 1 FROM delegations WHERE run_id=? AND workspace IS NOT NULL LIMIT 1",
                    (run_id,)).fetchone() is None:
        return
    prefix = f"refs/heads/maestro/{run_id}/"
    refs = [line.split(" ", 1) for line in git(root, "for-each-ref", "--format=%(objectname) %(refname)", prefix).splitlines()]
    with store.tx(conn):
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM branch_tips WHERE run_id=?", (run_id,)).fetchone()[0]
        for tip, ref in refs:
            if ref[len(prefix):] != INTEGRATION:
                conn.execute("INSERT OR IGNORE INTO branch_tips VALUES (?,?,?,?)", (run_id, ref[len(prefix):], tip, seq))


def _attribution(root: Path, conn, run_id: str) -> dict[str, set[str]]:
    """{commit: tasks it is attributed to}: the task(s) whose branch held it at its first recorded
    observation (from that task's own start: the run base, or a worker's base). A commit first seen
    in a parent and a worker at once is attributed to both: unchecked, the worker's hold wins."""
    starts = {r["task_id"]: r["worker_base_sha"] for r in conn.execute(
        "SELECT task_id, worker_base_sha FROM delegations WHERE run_id=? AND workspace IS NOT NULL", (run_id,))}
    base = store.get_run(conn, run_id)["base_sha"]
    first: dict[str, tuple[int, set]] = {}
    for r in conn.execute("SELECT task_id, tip, seq FROM branch_tips WHERE run_id=? ORDER BY seq", (run_id,)).fetchall():
        for c in git(root, "rev-list", r["tip"], f"^{starts.get(r['task_id'], base)}").split():
            if c not in first:
                first[c] = (r["seq"], {r["task_id"]})
            elif first[c][0] == r["seq"]:
                first[c][1].add(r["task_id"])
    return {c: tasks for c, (_, tasks) in first.items()}


def _descends(conn, run_id: str, task_id: str, ancestor: str) -> bool:
    while task_id:
        row = conn.execute("SELECT parent_task_id FROM delegations WHERE run_id=? AND task_id=?",
                           (run_id, task_id)).fetchone()
        task_id = row and row["parent_task_id"]
        if task_id == ancestor:
            return True
    return False


def check_delegations(root: Path, conn, run_id: str, task_id: str, wt: Path, nested_only: bool = False) -> None:
    """Every commit in `task_id`'s history since its base (the run base, or the worker base for a
    worker) is checked, independent of any worker branch's current tip:
    - a commit attributed to a worker (_attribution: recorded branch tips, never reflogs) must be
      in a passing worker check's commit set (each commit is checked on its own, see worker_check);
      with `nested_only` (a worker's own check) only workers delegated below `task_id` count;
    - a commit merged in from off the task's first-parent line must be in such a set too.
    Held commits of delegations from a superseded plan give `delegation_superseded`: their passed
    commits stay valid; the way out is to re-delegate under the current plan (a passing check of
    the new worker covers the commits) or to rewind this task's branch without them."""
    own = conn.execute("SELECT worker_base_sha FROM delegations WHERE run_id=? AND task_id=?", (run_id, task_id)).fetchone()
    base = own["worker_base_sha"] if own else store.get_run(conn, run_id)["base_sha"]
    history = git(wt, "rev-list", f"{base}..HEAD").split()
    if not history:
        return
    _record_tips(root, conn, run_id)
    attributed = _attribution(root, conn, run_id)
    first_parent = set(git(wt, "rev-list", "--first-parent", f"{base}..HEAD").split())
    pv = store.get_run(conn, run_id)["plan_version"]
    passed = {c for (r,) in conn.execute("SELECT result FROM worker_checks WHERE run_id=? AND ok=1", (run_id,))
              for c in json.loads(r).get("commits", [])}
    held, claimed = [], set()
    for d in conn.execute("SELECT * FROM delegations WHERE run_id=? AND task_id!=? AND workspace IS NOT NULL"
                          " ORDER BY task_id", (run_id, task_id)):
        if nested_only and not _descends(conn, run_id, d["task_id"], task_id):
            continue  # a worker's own check validates every commit of its range itself
        evidence = {c for c, tasks in attributed.items() if d["task_id"] in tasks}
        claimed |= evidence
        if bad := [c for c in history if c in evidence and c not in passed]:
            held.append({"task_id": d["task_id"], "commits": bad, "superseded": d["plan_version"] != pv})
    if stray := [c for c in history if c not in first_parent and c not in passed and c not in claimed]:
        held.append({"task_id": None, "reason": "unrecorded_merge", "commits": stray, "superseded": False})
    if not held:
        return
    if all(h["superseded"] for h in held):
        raise MaestroError(f"{task_id} contains unchecked commits of delegations from a superseded plan "
                           f"{[h['task_id'] for h in held]}: re-delegate under the current plan (and pass "
                           "worker_check) or rewind the branch without them", code="delegation_superseded",
                           delegations=held, commits=[c for h in held for c in h["commits"]])
    raise MaestroError(f"{task_id} contains worker changes without a passing worker check: "
                       f"{[h['task_id'] for h in held]}", code="delegation_held", delegations=held)
