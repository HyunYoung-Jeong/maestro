"""A/B review loop (spec §4.3, §4.4): candidate freeze and registered checks, the unique review
job run by a detached worker, long-poll `wait`, `respond`, recovery of interrupted jobs, and the
headless lead step used by `flow demo`.

Every required slot runs all of its phases (initial -> reveal -> reconciliation, see review_routing).
Mode C (parallel) builds its integrated candidate in integration.py and schedules through here.

Config (`orchestration/config.toml`):
    [checks.<id>]  command = ["argv", ...]   # absent command -> recorded as "not_run" (never "passed")
                   timeout_seconds = 600
                   outputs = true          # optional (ADR-0022): MAESTRO_OUTPUT_DIR outside the tree;
                                           # its files are hashed, its metrics.json recorded
                   reproduce = {runs = 2, tolerance = {rmse = 1e-6}}   # optional (ADR-0024)
    [adapters]     mode = "fake" | "real"     # env MAESTRO_ADAPTERS overrides; default "real".
                                              # Read once, at the run's first submit, and pinned in
                                              # its routing snapshot (run_mode); never re-read mid-run.
                   scenario = "path.json"     # fake scenario, repo-relative; env MAESTRO_FAKE_SCENARIO
    [review]       wait_seconds = 60, timeout_seconds = 1800, max_usd = <float, claude only>

Fake scenario JSON: {"<role>": step, "<role>#<n>": step} (see adapters/fake.py for steps). Call
numbers come from the invocations table, so they survive the detached worker and restarts.
"""

from __future__ import annotations

import hashlib
import decimal
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import MaestroError
from . import data as data_registry
from . import memory_bridge, packets, prompts, review_routing, sandbox, store, workspace
from .adapters import ADAPTERS, Budget, FakeAdapter
from .adapters import base as adapter_base
from .adapters.base import kill_attempt_groups, new_result
from .artifacts import canonical_json, pretty_json, sha256, write_once
from . import model_registry as mr
from .context import git
from .runs import TERMINAL
from .spec import PHASES, SINGLE_LEAD_MODES

FLOW = "./dev/flow"
DEFAULT_WAIT = 60
RETRY_AFTER = (0, 30, 60, 120)   # proposed extra wait after repeated short running returns
SPAWN_GRACE_S = 30               # a queued job without a pid is presumed starting this long
STATUSES = ("accepted", "fixed", "disputed", "needs_user")  # accepted: the author will fix it (not yet fixed)
DEFAULT_MAX_REAL_CALLS = 6          # per run; `[review] max_real_calls` (spec §4.3, ADR-0002 rule 2)
# Reviewer isolation (ADR-0008): always a fresh packet dir outside the repo as cwd, no runtime paths
# in argv/env/packet, no other slot's output before reveal. With `[review] isolation = "os"` (the
# default) real reviewers also run under a seatbelt profile that denies reads outside the packet
# (sandbox.py); "packet_only" must be chosen explicitly and is pinned in the routing snapshot.
RUNTIME_AUTHOR = {"GIT_AUTHOR_NAME": "maestro-runtime", "GIT_AUTHOR_EMAIL": "maestro@localhost.invalid",
                  "GIT_COMMITTER_NAME": "maestro-runtime", "GIT_COMMITTER_EMAIL": "maestro@localhost.invalid"}


# --- config and frozen inputs -------------------------------------------------------------------

def config(root: Path) -> dict:
    path = root / "orchestration" / "config.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text("utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise MaestroError(f"config.toml: {e}", code="invalid_config") from None


def adapter_mode(root: Path) -> str:
    mode = os.environ.get("MAESTRO_ADAPTERS") or config(root).get("adapters", {}).get("mode", "real")
    if mode not in ("fake", "real"):
        raise MaestroError(f"adapters mode must be fake or real, not {mode!r}", code="invalid_config")
    return mode


def preapproved_fallbacks(root: Path) -> list[str]:
    """`[routing] preapproved_fallbacks`: roles whose `preapproved_low_risk` fallback the operator
    approved (spec 2.3: never applied automatically before that). Pinned at submit."""
    v = config(root).get("routing", {}).get("preapproved_fallbacks", [])
    if not isinstance(v, list) or not all(isinstance(r, str) for r in v):
        raise MaestroError("[routing] preapproved_fallbacks must be a list of role names", code="invalid_config")
    return sorted(set(v))


def review_isolation(root: Path) -> str:
    """`[review] isolation` (read at submit, pinned in routing-vN.json): "os" (default) or "packet_only"."""
    v = config(root).get("review", {}).get("isolation", "os")
    if v not in sandbox.MODES:
        raise MaestroError(f"[review] isolation must be one of {list(sandbox.MODES)}, not {v!r}", code="invalid_config")
    return v


def _isolation(conn, root: Path, run_id: str, plan_version: int) -> str:
    """The pinned isolation mode of a plan version; real adapters only (fake calls run nothing)."""
    routing = _frozen_json(conn, root, run_id, f"routing-v{plan_version}.json")
    if routing.get("adapters_mode") != "real":
        return "packet_only"
    return routing.get("review_isolation", "os")  # pre-alpha routing without the key: the strict mode


def isolation_label(conn, root: Path, run_id: str, plan_version: int) -> str:
    return sandbox.OS_LABEL if _isolation(conn, root, run_id, plan_version) == "os" else sandbox.PACKET_LABEL


def wait_seconds(root: Path) -> float:
    v = config(root).get("review", {}).get("wait_seconds", DEFAULT_WAIT)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        raise MaestroError("[review] wait_seconds must be a positive number", code="invalid_config")
    return v


def _budget(root: Path) -> Budget:
    r = config(root).get("review", {})
    t = r.get("timeout_seconds", 1800)
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
        raise MaestroError("[review] timeout_seconds must be a positive number", code="invalid_config")
    return Budget(timeout_s=t, max_usd=r.get("max_usd"))


def _run_dir(root: Path, run_id: str) -> Path:
    return root / ".maestro" / "runs" / run_id


def _frozen_json(conn, root: Path, run_id: str, rel: str) -> dict:
    data = store.read_frozen(conn, run_id, _run_dir(root, run_id), rel)
    if data is None:
        raise MaestroError(f"{rel} is missing or does not match its recorded hash", code="artifact_missing",
                           path=rel)
    return json.loads(data)


def plan_of(conn, root: Path, run) -> dict:
    """The frozen plan; its frozen review policy must be intact too (a missing or changed policy
    blocks review and completion)."""
    if run["plan_version"] is None:
        raise MaestroError("the run has no submitted plan", code="no_plan")
    plan = _frozen_json(conn, root, run["run_id"], f"plan-v{run['plan_version']}.json")
    _frozen_json(conn, root, run["run_id"], plan["review_policy_ref"])
    return plan


def lead_task(plan: dict) -> dict:
    if plan["mode"] not in SINGLE_LEAD_MODES:
        raise MaestroError(f"mode {plan['mode']!r} has no single lead task", code="mode_not_implemented")
    return plan["tasks"][0]


def review_task(plan: dict) -> str:
    """The task id whose candidate the reviews cover: the integrated candidate in mode C."""
    return "integration" if plan["mode"] == "parallel" else plan["tasks"][0]["task_id"]


def scope_paths(plan: dict, scope_id: str) -> list[str] | None:
    """Paths one review scope covers. A/B: None (the whole candidate). C: the task's owned paths,
    plus the integration paths when its owner integrates (spec 4.3: the counterpart reviews them)."""
    if plan["mode"] != "parallel":
        return None
    t = next(t for t in plan["tasks"] if t["task_id"] == scope_id)
    extra = plan["integration"]["owned_paths"] if plan["integration"]["owner"] == t["owner"] else []
    return t["owned_paths"] + extra


def role_cfg(conn, root: Path, run, role: str) -> dict:
    routing = _frozen_json(conn, root, run["run_id"], f"routing-v{run['plan_version']}.json")
    if role not in routing["roles"]:
        raise MaestroError(f"role {role!r} is not in the frozen routing", code="invalid_models", role=role)
    return {**routing["roles"][role], "role": role}


def run_mode(conn, root: Path, run) -> str:
    """The adapters mode pinned in the run's routing snapshot at its first submit. Config and env
    changes after that never switch a run between fake and real."""
    if run["plan_version"] is None:
        raise MaestroError("the run has no submitted plan", code="no_plan")
    mode = _frozen_json(conn, root, run["run_id"], f"routing-v{run['plan_version']}.json").get("adapters_mode")
    if mode not in ("fake", "real"):
        raise MaestroError("the routing snapshot has no pinned adapters mode", code="invalid_models")
    return mode


def _check_roles(conn, root: Path, run, roles) -> None:
    """Real mode refuses before any state change or job when a role is unconfigured."""
    if run_mode(conn, root, run) == "fake":
        return
    status = {}
    for r in roles:  # recomputed from the frozen role config with the current validation rules
        cfg = role_cfg(conn, root, run, r)
        status[r] = mr.real_status(cfg["model_id"], cfg["effort"], cfg.get("effort_map"), cfg["adapter"])
    bad = {r: v for r, v in status.items() if v != "configured"}
    if bad:
        raise MaestroError(f"roles not configured for real calls: {sorted(bad)} (set model_id and an "
                           "effort_map entry in models.yaml, or use [adapters] mode = \"fake\")",
                           code="role_unconfigured", roles=sorted(bad), reasons=bad)


def _scenario(root: Path) -> dict:
    rel = os.environ.get("MAESTRO_FAKE_SCENARIO") or config(root).get("adapters", {}).get("scenario")
    if not rel:
        return {}
    try:
        doc = json.loads((root / rel).read_bytes())
    except (OSError, ValueError) as e:
        raise MaestroError(f"fake scenario {rel!r}: {e}", code="invalid_config") from None
    out = {}
    for key, step in doc.items():
        role, _, n = key.partition("#")
        out[(role, int(n)) if n else role] = step
    return out


def _adapter_name(conn, root: Path, run, role: str) -> str:
    """Resolved once per invocation and stored on its row; the call uses only that name."""
    if run_mode(conn, root, run) == "fake":
        return FakeAdapter.name
    return role_cfg(conn, root, run, role)["adapter"]


def _adapter(root: Path, name: str, role: str, method: str, call_no: int, controller: str | None = None):
    """`name` is the invocation row's adapter; call_no comes from _start_invocation. A real claude or
    codex task with `controller: interactive` runs in the studio's pane (ADR-0014)."""
    if name == FakeAdapter.name:
        fake = FakeAdapter(_scenario(root))
        fake._n[(method, role)] = call_no - 1  # the adapter adds 1 for this call
        return fake
    if controller == "interactive" and name in ("claude", "codex"):
        from .adapters import interactive
        return interactive.adapter(root, name)
    return ADAPTERS[name]


def _interactive(spec: dict) -> bool:
    return spec.get("controller") == "interactive" and spec.get("adapter") in ("claude", "codex")


def _invoke(root: Path, name: str, cfg: dict, method: str, call_no: int, job_id: str, attempt_id: str,
            cwd: Path, call, controller: str | None = None):
    """Run `call(adapter)`. Any exception becomes a failed result, so the invocation row is
    always finished (never left in flight by an adapter bug)."""
    try:
        return call(_adapter(root, name, cfg["role"], method, call_no, controller))
    except Exception as e:  # noqa: BLE001
        return new_result(name, cfg, job_id, attempt_id, cwd).fail("adapter_error", f"{type(e).__name__}: {e}")


def real_cap(conn, root: Path, run_id: str) -> int | None:
    """Per-run cap on real invocations (None in fake mode). Decisions may add `extra_real_calls`."""
    if run_mode(conn, root, store.get_run(conn, run_id)) == "fake":
        return None
    cap = config(root).get("review", {}).get("max_real_calls", DEFAULT_MAX_REAL_CALLS)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
        raise MaestroError("[review] max_real_calls must be a non-negative integer", code="invalid_config")
    return cap + _extra(conn, run_id, "extra_real_calls")


def _start_invocation(conn, run_id, job_id, method, role, adapter, cap: int | None = None,
                      intent: dict | None = None, guard=None) -> tuple[int, str, int]:
    """Insert the invocation row and allocate its per-(run, role, method) call number in one tx.
    With a cap, refuse (`real_call_cap`) instead of inserting once the run's real calls reach it.
    `guard(conn)` runs in the same tx and may refuse by raising (attempt limits, a run that ended).
    `intent` (requested model, fallback approval) is the row's result until the call finishes, so
    an interrupted call keeps its audit trail."""
    attempt_id = f"A-{uuid.uuid4().hex[:12]}"
    with store.tx(conn):
        if guard is not None:
            guard(conn)
        if cap is not None:
            used = conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND adapter!='fake' AND method NOT IN"
                                " ('slack_voice','slack_chat')", (run_id,)).fetchone()[0]  # Slack talk: own cap
            if used >= cap:
                raise MaestroError(f"real-call cap reached ({used}/{cap})", code="real_call_cap",
                                   used=used, cap=cap)
        inv_id = conn.execute("INSERT INTO invocations (run_id, job_id, attempt_id, method, role, adapter,"
                              " result, created_at) VALUES (?,?,?,?,?,?,?,?)",
                              (run_id, job_id, attempt_id, method, role, adapter,
                               json.dumps({**intent, "attempt_id": attempt_id, "in_flight": True}) if intent else None,
                               store.now())).lastrowid
        n = conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND role=? AND method=? AND id<=?",
                         (run_id, role, method, inv_id)).fetchone()[0]
    return inv_id, attempt_id, n


def _finish_invocation(conn, inv_id: int, res) -> None:
    conn.execute("UPDATE invocations SET ok=?, result=? WHERE id=?",
                 (int(res.ok), json.dumps(asdict(res), ensure_ascii=False, default=str), inv_id))


# --- queries ------------------------------------------------------------------------------------

def job(conn, run_id: str, job_id: str):
    row = conn.execute("SELECT * FROM review_jobs WHERE job_id=? AND run_id=?", (job_id, run_id)).fetchone()
    if row is None:
        raise MaestroError(f"unknown review job {job_id!r} for run {run_id}", code="unknown_job", job_id=job_id)
    return row


def round_jobs(conn, run_id: str, plan_version, round_=None) -> list:
    if round_ is None:
        round_ = conn.execute("SELECT MAX(round) FROM review_jobs WHERE run_id=? AND plan_version=?",
                              (run_id, plan_version)).fetchone()[0]
    return conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND plan_version=? AND round=?"
                        " ORDER BY review_slot_id, phase", (run_id, plan_version, round_)).fetchall()


def latest_candidate(conn, run_id: str, plan_version, task_id: str):
    return conn.execute("SELECT * FROM candidates WHERE run_id=? AND plan_version=? AND task_id=?"
                        " ORDER BY seq DESC LIMIT 1", (run_id, plan_version, task_id)).fetchone()


def record_candidate(conn, run_id: str, plan_version: int, task_id: str, base_sha: str, frozen: dict) -> bool:
    """Inside tx: record a frozen candidate once. Re-submitting an older candidate makes it the
    latest again by raising its seq; the row itself is never replaced. Returns True if it changed."""
    cand = frozen["candidate"]
    for rel, digest in frozen["files"].items():
        store.record_artifact(conn, run_id, rel, digest)
    latest = latest_candidate(conn, run_id, plan_version, task_id)
    if latest is not None and latest["candidate_id"] == cand["candidate_id"]:
        return False
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM candidates WHERE run_id=?", (run_id,)).fetchone()[0]
    cur = conn.execute("UPDATE candidates SET seq=? WHERE run_id=? AND plan_version=? AND task_id=? AND candidate_id=?",
                       (seq, run_id, plan_version, task_id, cand["candidate_id"]))
    if not cur.rowcount:
        conn.execute("INSERT INTO candidates (run_id, plan_version, task_id, candidate_id, candidate_sha, base_sha,"
                     " path, seq, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (run_id, plan_version, task_id, cand["candidate_id"], cand["candidate_sha"], base_sha,
                      frozen["path"], seq, store.now()))
    return True


def _extra(conn, run_id: str, key: str) -> int:
    rows = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='run_decision_recorded'",
                        (run_id,)).fetchall()
    return sum(json.loads(r[0]).get(key, 0) for r in rows)


def _limits(conn, run_id: str, plan: dict) -> tuple[int, int]:
    extra = _extra(conn, run_id, "extra_review_rounds")
    per_round = calls_per_round(plan)
    b = plan["budget"]
    return b["max_review_rounds"] + extra, b["max_review_calls"] + extra * per_round


def calls_per_round(plan: dict) -> int:
    """Review calls one round needs: every phase of every required slot (spec 4.3 budget)."""
    return sum(len(s["phases"]) for s in review_routing.required_slots(plan))


def _job_dir(root: Path, j) -> Path:
    return (_run_dir(root, j["run_id"]) / "reviews" / j["scope_id"] / j["reviewer"] / j["review_slot_id"]
            / j["phase"] / j["job_id"])


def job_view(j) -> dict:
    return {k: j[k] for k in ("job_id", "state", "round", "scope_id", "reviewer", "review_slot_id", "phase",
                              "role", "level", "candidate_id", "plan_version", "packet_id", "attempts",
                              "result_ref", "failure", "failure_detail", "poll_count")}


# --- liveness and reconciliation ----------------------------------------------------------------

def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)  # our own child (tests, demo): reap a zombie
        return reaped == 0
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True  # ponytail: pid reuse could make a dead worker look alive; add a start-time check if seen


def reconcile(conn, run_id: str) -> list[str]:
    """Mark queued/running jobs whose worker is gone `interrupted` (never empty findings). If the
    run is reviewing and no job is still live, the run becomes `interrupted`."""
    rows = conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND state IN ('queued','running')",
                        (run_id,)).fetchall()
    dead = [r for r in rows
            if (r["pid"] is None and time.time() - r["created_ts"] > SPAWN_GRACE_S)
            or (r["pid"] is not None and not _alive(r["pid"]))]
    if not dead:
        return []
    done = []
    with store.tx(conn):
        for r in dead:  # only the worker we observed: a restarted job has a new pid/attempt/created_ts
            cur = conn.execute("UPDATE review_jobs SET state='interrupted', updated_at=? WHERE job_id=? AND state=?"
                               " AND pid IS ? AND attempts=? AND heartbeat_at IS ? AND created_ts=?",
                               (store.now(), r["job_id"], r["state"], r["pid"], r["attempts"], r["heartbeat_at"],
                                r["created_ts"]))
            if cur.rowcount:
                done.append(r)
                store.append_event(conn, run_id, "review_job_interrupted",
                                   {"job_id": r["job_id"], "pid": r["pid"], "attempt": r["attempts"],
                                    "reason": "worker process gone"})
        # only jobs of the current plan and round can interrupt the run; superseded ones are history
        run = store.get_run(conn, run_id)
        cur_jobs = round_jobs(conn, run_id, run["plan_version"]) if run["plan_version"] else []
        ids = {j["job_id"] for j in cur_jobs}
        live = [j for j in cur_jobs if j["state"] in ("queued", "running")]
        current = [r["job_id"] for r in done if r["job_id"] in ids]
        if current and not live and run["state"] == "reviewing":
            store.apply_transition(conn, run_id, "external_result_unknown", {"jobs": current})
    return [r["job_id"] for r in done]


# --- the worker ---------------------------------------------------------------------------------

# Worker bootstrap under `python -I`: the import path is passed explicitly (argv[1], JSON) and comes first.
WORKER_BOOT = "import sys, json; sys.path[:0] = json.loads(sys.argv.pop(1)); "
WORKER_MAIN = WORKER_BOOT + "from maestro.cli import main; sys.exit(main(sys.argv[1:]))"


def worker_paths(root: Path) -> list[str]:
    """The parent's import path for the worker: the directory the running `maestro` package came from
    first, then the parent's other path entries (user site, venv, editable installs), minus the cwd and
    anything inside the project, so the project can never shadow the runtime."""
    import maestro
    own = str(Path(maestro.__file__).resolve().parent.parent)
    proj = Path(root).resolve()
    out = [own]
    for p in sys.path:
        if not p or p in out:
            continue
        rp = Path(p).resolve()
        if rp == proj or rp.is_relative_to(proj) or rp == Path.cwd().resolve():
            continue
        out.append(p)
    return out


def spawn(root: Path, conn, run_id: str, job_id: str) -> int:
    """Start the `_run-job` worker detached (own session, stdin closed) with the same interpreter in
    isolated mode (`-I`: no cwd, no PYTHONPATH, no user site) and the parent's import path passed
    explicitly (worker_paths): a user-site install still works, the project cannot shadow it."""
    j = job(conn, run_id, job_id)
    d = _job_dir(root, j)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "worker.log", "ab") as log:
        proc = subprocess.Popen([sys.executable, "-I", "-c", WORKER_MAIN, json.dumps(worker_paths(root)), "_run-job", run_id, job_id],
                                cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    with store.tx(conn):
        conn.execute("UPDATE review_jobs SET pid=?, updated_at=? WHERE job_id=? AND state='queued'",
                     (proc.pid, store.now(), job_id))
    return proc.pid


PACKET_PREFIX = "maestro-packet-"


def _materialized(root: Path, pk: dict, j, studio: bool = False) -> Path:
    """A fresh packet dir outside the repository (the reviewer's cwd): nothing above it leads to
    the run dir, the state DB or other reviewers' results. Removed here if materializing fails,
    else by the caller; `resume --restart` sweeps what a killed worker left."""
    dest = sandbox.packet_dir(root, f"{j['run_id']}-{j['job_id']}", studio)
    try:
        packets.materialize(pk, dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def _sweep_packets(conn, run_id: str, live=("queued", "running")) -> None:
    """Remove packet dirs left by killed workers of this run's jobs that are not live now."""
    for (job_id,) in conn.execute(f"SELECT job_id FROM review_jobs WHERE run_id=? AND state NOT IN"
                                  f" ({','.join('?' * len(live))})", (run_id, *live)):
        tmp = Path(sandbox.system_tmp())
        for parent in (tmp, tmp / sandbox.STUDIO_PARENT):
            for d in parent.glob(f"{PACKET_PREFIX}{run_id}-{job_id}-*"):
                shutil.rmtree(d, ignore_errors=True)


def run_job(root: Path, conn, run_id: str, job_id: str) -> dict:
    """Body of the hidden `_run-job` command (the detached worker)."""
    with store.tx(conn):
        j = job(conn, run_id, job_id)
        if j["state"] != "queued":
            return {"job_id": job_id, "state": j["state"], "skipped": True}
        if why := _job_stale(conn, run_id, j):  # never invoke for a cancelled/done run or an old plan/round
            conn.execute("UPDATE review_jobs SET state='failed', failure=?, failure_detail=?, updated_at=?"
                         " WHERE job_id=?", (why[0], why[1], store.now(), job_id))
            store.append_event(conn, run_id, "review_job_failed", {"job_id": job_id, "failure": why[0]})
            return {"job_id": job_id, "state": "failed", "failure": why[0]}
        conn.execute("UPDATE review_jobs SET state='running', pid=?, heartbeat_at=?, attempts=attempts+1,"
                     " updated_at=? WHERE job_id=?", (os.getpid(), store.now(), store.now(), job_id))
        store.append_event(conn, run_id, "review_job_started", {"job_id": job_id, "pid": os.getpid(),
                                                                 "attempt": j["attempts"] + 1})
    try:
        return _run_claimed(root, conn, run_id, job(conn, run_id, job_id))
    except Exception as e:  # noqa: BLE001 - any worker error fails the job; it is never "no findings"
        with store.tx(conn):
            conn.execute("UPDATE review_jobs SET state='failed', failure='worker_error', failure_detail=?,"
                         " updated_at=? WHERE job_id=? AND state='running' AND pid=?",
                         (f"{type(e).__name__}: {e}"[:2000], store.now(), job_id, os.getpid()))
            store.append_event(conn, run_id, "review_job_failed", {"job_id": job_id, "failure": "worker_error"})
        raise


def _job_stale(conn, run_id: str, j) -> tuple[str, str] | None:
    """Inside tx: why a queued job must not run now, or None."""
    run = store.get_run(conn, run_id)
    if run["state"] in TERMINAL:
        return "run_" + run["state"], f"the run is {run['state']}"
    cur = round_jobs(conn, run_id, j["plan_version"])
    if run["plan_version"] != j["plan_version"] or not cur or cur[0]["round"] != j["round"]:
        return "superseded", f"plan v{run['plan_version']} round {cur[0]['round'] if cur else None} replaced it"
    return None


def _created_spec(conn, run_id: str, j) -> dict:
    """The spec frozen on the job row, which must be the one sealed in its creation event and
    must still describe the row (role, reviewer) and an independent reviewer."""
    sealed = _created_record(conn, run_id, j["job_id"]) or {}
    spec = json.loads(j["spec"]) if j["spec"] else None
    if spec is None or sealed.get("spec") != spec or (spec["role"], spec["reviewer"]) != (j["role"], j["reviewer"]) \
            or spec["role"] != f"{spec['reviewer']}_reviewer" or spec["reviewer"] == spec["owner"]:
        raise MaestroError(f"job {j['job_id']} no longer matches the role/reviewer it was created with",
                           code="artifact_mismatch", job_id=j["job_id"])
    return spec


def _run_claimed(root: Path, conn, run_id: str, j) -> dict:
    # a queued job may start long after scheduling: its plan's frozen policy must still be intact
    plan = _frozen_json(conn, root, run_id, f"plan-v{j['plan_version']}.json")
    _frozen_json(conn, root, run_id, plan["review_policy_ref"])
    spec = _created_spec(conn, run_id, j)
    if (bound := (_created_record(conn, run_id, j["job_id"]) or {}).get("packet_id")) != j["packet_id"]:
        raise MaestroError(f"job {j['job_id']} points at packet {j['packet_id']}, not the packet {bound} it was "
                           "created with", code="artifact_mismatch", job_id=j["job_id"])
    pk = packets.load_packet(conn, root, run_id, j["packet_id"])
    packet_dir = _materialized(root, pk, j, _interactive(spec))
    try:
        return _run_in_packet(root, conn, run_id, j, spec, pk, packet_dir)
    finally:
        shutil.rmtree(packet_dir, ignore_errors=True)


def _created_record(conn, run_id: str, job_id: str) -> dict | None:
    """The job's record in the append-only event that inserted it (packet, spec)."""
    for (payload,) in conn.execute("SELECT payload FROM events WHERE run_id=? AND type IN"
                                   " ('validation_passed','review_phase_started')", (run_id,)):
        doc = json.loads(payload)
        for rec in doc.get("isolation") or doc.get("jobs") or []:
            if isinstance(rec, dict) and rec.get("job_id") == job_id:
                return rec
    return None


def _run_in_packet(root: Path, conn, run_id: str, j, spec: dict, pk: dict, packet_dir: Path) -> dict:
    job_id = j["job_id"]
    cfg, name = spec["role_cfg"], spec["adapter"]
    initial = j["phase"] == "initial"
    canaries = packets.load_config(root)["canaries"]  # screened at submit; again with today's canaries
    focus = [f for f in review_routing.focus(_frozen_json(conn, root, run_id, f"review-policy-v{j['plan_version']}"
                                                          ".json"), j["scope_id"])
             if not packets.has_secret(f, canaries)]
    prompt = prompts.reviewer(pk, focus) if initial else prompts.phase_reviewer(pk, j["phase"], focus)
    schema = review_routing.FINDINGS_SCHEMA if initial else review_routing.VERDICTS_SCHEMA
    try:
        inv_id, attempt_id, n = _start_invocation(conn, run_id, job_id, "review", spec["role"], name,
                                                  real_cap(conn, root, run_id))
    except MaestroError as e:
        if e.code != "real_call_cap":
            raise
        with store.tx(conn):  # never a silent extra call: the user decides
            conn.execute("UPDATE review_jobs SET state='failed', failure='real_call_cap', failure_detail=?,"
                         " updated_at=? WHERE job_id=?", (str(e), store.now(), job_id))
            store.append_event(conn, run_id, "review_job_failed", {"job_id": job_id, "failure": "real_call_cap"})
            if store.get_run(conn, run_id)["state"] == "reviewing":
                store.apply_transition(conn, run_id, "decision_required",
                                       {"reason": "real_call_cap", **e.details})
        return {"job_id": job_id, "state": "failed", "failure": "real_call_cap"}
    # OS isolation: the CLI may not read the project (worktrees, .maestro), the run dir or any other packet
    iso = {"sandbox": sandbox.Spec(deny=(str(root), str(_run_dir(root, run_id))), packet=str(packet_dir))} \
        if name != FakeAdapter.name and spec["isolation"] == "os" else {}
    res = _invoke(root, name, cfg, "review", n, job_id, attempt_id, packet_dir,
                  lambda a: a.review(packet_dir, schema, cfg, _budget(root), prompt=prompt,
                                     out_dir=_job_dir(root, j) / "attempts", job_id=job_id,
                                     attempt_id=attempt_id, **iso),
                  controller=spec.get("controller"))
    if res.ok:
        ids = [f["id"] for f in res.payload["findings"]]
        if len(ids) != len(set(ids)):
            res.fail("schema_violation", f"duplicate finding ids: {ids}")
    inputs = {}
    if res.ok and not initial:  # verdicts on exactly the records sealed in the packet
        problem, inputs = review_routing.check_verdicts(pk, res.payload)
        if problem:
            res.fail("schema_violation", problem)
    rel = _result_rel(root, j)
    with evaluating(root, conn, run_id):
        _finish_invocation(conn, inv_id, res)
        if not res.ok:
            conn.execute("UPDATE review_jobs SET state='failed', failure=?, failure_detail=?, updated_at=?"
                         " WHERE job_id=?", (res.failure, res.failure_detail, store.now(), job_id))
            store.append_event(conn, run_id, "review_job_failed",
                               {"job_id": job_id, "failure": res.failure, "attempt_id": res.attempt_id})
            return {"job_id": job_id, "state": "failed", "failure": res.failure}
        doc = {"schema_version": 1, "job_id": job_id, "candidate_id": j["candidate_id"],
               "scope_id": j["scope_id"], "reviewer": j["reviewer"], "round": j["round"],
               "review_slot_id": j["review_slot_id"], "phase": j["phase"],
               "attempt_id": res.attempt_id, "findings": res.payload["findings"]}
        if not initial:  # earlier records stay as they are; their hashes say which ones were judged
            doc |= {"verdicts": res.payload["verdicts"], "inputs": inputs}
        # The DB record is authoritative: a file left unrecorded by a crashed attempt is replaced.
        store.freeze(conn, run_id, _run_dir(root, run_id), rel, pretty_json(doc))
        conn.execute("UPDATE review_jobs SET state='done', result_ref=?, failure=NULL, failure_detail=NULL,"
                     " updated_at=? WHERE job_id=?", (rel, store.now(), job_id))
        store.append_event(conn, run_id, "review_job_done",
                           {"job_id": job_id, "result_ref": rel, "findings": len(doc["findings"]),
                            "blocking": sum(f["severity"] == "blocking" for f in doc["findings"])})
        _maybe_stored(conn, root, run_id, j)
    advance(root, conn, run_id, j["plan_version"], j["round"])  # the next phase, if one is due
    return {"job_id": job_id, "state": "done", "result_ref": rel}


def _result_rel(root: Path, j) -> str:
    return str((_job_dir(root, j) / "findings.json").relative_to(_run_dir(root, j["run_id"])))


def _result(conn, root: Path, j) -> dict:
    """A job's stored result, read once by its recorded hash. The path is fixed by the job (a row
    pointing at another job's record is refused) and the record must name this job."""
    if j["result_ref"] != _result_rel(root, j):
        raise MaestroError(f"job {j['job_id']} points at {j['result_ref']!r}, not its own result",
                           code="artifact_mismatch", job_id=j["job_id"])
    doc = _frozen_json(conn, root, j["run_id"], j["result_ref"])
    if (doc.get("job_id"), doc.get("review_slot_id"), doc.get("phase")) != (j["job_id"], j["review_slot_id"], j["phase"]):
        raise MaestroError(f"{j['result_ref']} is not the result of job {j['job_id']}", code="artifact_mismatch",
                           job_id=j["job_id"])
    return doc


def _maybe_stored(conn, root: Path, run_id: str, j) -> None:
    """Inside tx: reviewing -> responding once every phase of every required slot of the job's
    round is done (a phase still to start keeps the run reviewing)."""
    run = store.get_run(conn, run_id)
    if run["state"] != "reviewing" or run["plan_version"] != j["plan_version"]:
        return
    jobs = round_jobs(conn, run_id, j["plan_version"], j["round"])
    current = round_jobs(conn, run_id, j["plan_version"])[0]["round"]
    if j["round"] == current and all(x["state"] == "done" for x in jobs) \
            and review_routing.next_phase(plan_of(conn, root, run), jobs) is None:
        store.apply_transition(conn, run_id, "reviews_stored",
                               {"round": j["round"], "jobs": [x["job_id"] for x in jobs],
                                "result_refs": [x["result_ref"] for x in jobs]})
        _evaluate(conn, root, run_id)  # responses that arrived while another job was still running


def advance(root: Path, conn, run_id: str, plan_version: int, round_: int) -> list[str]:
    """After a job of `round_` finished: start the next phase once every job of the round is done."""
    run = store.get_run(conn, run_id)
    if run["state"] != "reviewing" or run["plan_version"] != plan_version:
        return []
    jobs = round_jobs(conn, run_id, plan_version, round_)
    current = round_jobs(conn, run_id, plan_version)
    if not jobs or current[0]["round"] != round_ or any(j["state"] != "done" for j in jobs):
        return []
    nxt = review_routing.next_phase(plan_of(conn, root, run), jobs)
    return schedule_phase(root, conn, run_id, plan_version, round_, nxt[0]) if nxt else []


def schedule_phase(root: Path, conn, run_id: str, plan_version: int, round_: int, phase: str) -> list[str]:
    """Start `phase` jobs of `plan_version`'s round `round_`, once. Slots, packets and the final
    insert all use that plan version (a later plan makes this a no-op). Every earlier result of the
    round must be stored and intact by its recorded hash (else `initial_missing`/`artifact_missing`);
    those hashes are sealed in `review_phase_started`."""
    run = store.get_run(conn, run_id)
    if run["plan_version"] != plan_version:
        return []
    versions = (plan_version, run["brief_version"])
    plan = plan_of(conn, root, run)
    jobs = round_jobs(conn, run_id, plan_version, round_)
    earlier = review_routing.gate(plan, jobs, phase)
    for j in jobs:  # every sealed record, not only the ones some packet shows
        if j["job_id"] in earlier:
            _result(conn, root, j)
    sealed = {jid: store.artifact_sha(conn, run_id, ref) for jid, ref in earlier.items()}
    have = {(j["review_slot_id"], j["phase"]) for j in jobs}
    slots = [s for s in review_routing.required_slots(plan) if phase in s["phases"] and (s["slot_id"], phase) not in have]
    if not slots:
        return []
    row = conn.execute("SELECT path FROM candidates WHERE run_id=? AND plan_version=? AND candidate_id=?",
                       (run_id, versions[0], jobs[0]["candidate_id"])).fetchone()
    cand = _frozen_json(conn, root, run_id, f"{row['path']}/candidate.json")
    val = _validation_of(conn, run_id, cand["candidate_id"])
    checks, damage = evidence_shown(root, conn, run_id, plan, cand["candidate_sha"], val)
    evidence = {"checks.json": checks_evidence([  # said, and it blocks completion
        {"check": None, "candidate_sha": cand["candidate_sha"], "status": "not_run",
         "reason": "no intact validation record; its values are withheld", "problems": damage}] if damage else checks)}
    tree = _checkout(root, run_id, cand)
    try:
        specs = []
        for s in slots:
            prior = review_routing.prior_jobs(s, phase, jobs)
            pk, level, role, seen = _slot_packet(conn, root, run, plan, s, phase, cand, tree, evidence, prior)
            if pk["status"] != "ready":
                with store.tx(conn):
                    if _phase_current(conn, root, run_id, versions, round_, plan, phase, cand, sealed):
                        store.apply_transition(conn, run_id, "decision_required",
                                               {"reason": "packet_blocked", "phase": phase, "slot_id": s["slot_id"],
                                                "packet": {k: pk.get(k) for k in ("code", "missing", "secrets")}})
                return []
            specs.append((s, phase, level, role, pk["packet_id"], seen))
    finally:
        _discard(root, tree)
    with store.tx(conn):
        if not _phase_current(conn, root, run_id, versions, round_, plan, phase, cand, sealed):
            return []  # changed meanwhile, or another worker already started this phase
        inserted = _insert_jobs(conn, root, run_id, plan, versions, cand["candidate_id"], round_, specs)
        if inserted:
            store.append_event(conn, run_id, "review_phase_started",
                               {"round": round_, "phase": phase, "sealed": sealed, "jobs": inserted,
                                "isolation_level": isolation_label(conn, root, run_id, versions[0])})
    for jid in [x["job_id"] for x in inserted]:
        spawn(root, conn, run_id, jid)
    return [x["job_id"] for x in inserted]


def _phase_current(conn, root: Path, run_id: str, versions: tuple, round_: int, plan, phase: str, cand,
                   sealed: dict) -> bool:
    """Inside tx: the run is still reviewing `versions`' round `round_` of `cand`, every job of it
    done, and the sealed earlier results are the same bytes (re-read and hash-checked now, not
    just their recorded hashes; a changed file raises artifact_missing)."""
    cur = store.get_run(conn, run_id)
    now = round_jobs(conn, run_id, versions[0], round_)
    if cur["state"] != "reviewing" or (cur["plan_version"], cur["brief_version"]) != versions or not now \
            or round_jobs(conn, run_id, versions[0])[0]["round"] != round_ or any(j["state"] != "done" for j in now) \
            or any(j["candidate_id"] != cand["candidate_id"] for j in now):
        return False
    earlier, seen = review_routing.gate(plan, now, phase), {}
    for j in now:
        if j["job_id"] in earlier:
            _result(conn, root, j)  # the bytes again, against the recorded hash
            seen[j["job_id"]] = store.artifact_sha(conn, run_id, j["result_ref"])
    return seen == sealed


def _data_paths(root: Path, run_id: str, plan_version: int) -> list[str]:
    """Project-relative paths (every spelling) of all registered data: the plan version's frozen entries and
    today's registry, whether or not a check reads them. A diff touching one never reaches a reviewer."""
    entries = [*data_registry.frozen(root, run_id, plan_version).values(), *data_registry.load(root).values()]
    return sorted({r for e in entries for r in data_registry.project_rel(root, e["path"]) if r != "."})


def _slot_packet(conn, root: Path, run, plan, slot, phase, cand, tree, evidence, prior):
    """The packet of one (slot, phase) job: its scope of the candidate, at the phase's level, with
    exactly the review records the phase may see. Returns (packet, level, role, {job_id: sha256})."""
    level = review_routing.phase_level(slot, phase)
    role = f"{slot['reviewer']}_reviewer"
    task = next(t for t in plan["tasks"] if t["task_id"] == slot["scope_id"])
    paths = scope_paths(plan, slot["scope_id"])
    changes = [c for c in cand["changes"] if paths is None or workspace.in_scope(c["path"], paths)]
    files = sorted({c["path"] for c in changes if c["kind"] not in ("D", "R-from", "C-from")})
    if paths is None:
        row = conn.execute("SELECT path FROM candidates WHERE run_id=? AND plan_version=? AND candidate_id=?",
                           (run["run_id"], plan["plan_version"], cand["candidate_id"])).fetchone()
        data = store.read_frozen(conn, run["run_id"], _run_dir(root, run["run_id"]), f"{row['path']}/change.diff")
        if data is None:  # the frozen bytes or nothing: a replaced diff never reaches a reviewer
            raise MaestroError(f"{row['path']}/change.diff is missing or does not match its recorded hash",
                               code="artifact_missing", path=f"{row['path']}/change.diff")
        diff = data.decode("utf-8", "replace")
    else:
        diff = git(tree, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", cand["base_sha"],
                   cand["candidate_sha"], "--", *sorted({f":(literal){c['path']}" for c in changes})) if changes else ""
    mem = _memory(conn, root, run, role=role, level=level, destination=slot["reviewer"], task_id=task["task_id"],
                  job_id=f"review-{slot['slot_id']}", query=task["deliverable"])
    reviews_seen, hashes = review_routing.prior_material(conn, root, run["run_id"], prior)
    pk = packets.build_packet(conn, root, run["run_id"], task_id=task["task_id"],
                              role=f"reviewer:{slot['slot_id']}:{phase}", level=level, destination=slot["reviewer"],
                              memory=mem, prior_reviews=reviews_seen,
                              candidate={"root": tree, "commit": cand["candidate_sha"], "diff": diff, "files": files,
                                         "paths": sorted({c["path"] for c in changes}),
                                         "data_paths": _data_paths(root, run["run_id"], plan["plan_version"]),
                                         "claims": _dispute_claims(conn, root, run, cand, slot["scope_id"]),
                                         "evidence": evidence})
    if pk["status"] == "ready":
        review_routing.check_isolation(pk, phase, prior)
    return pk, level, role, hashes


def _dispute_claims(conn, root: Path, run, cand: dict, scope_id: str) -> str | None:
    """The author's disputes of earlier findings on THIS candidate, with their grounds: an author claim the
    next round's reviewers judge independently (packets exclude author claims below L1, so a blind L0 review
    never sees it)."""
    lines = []
    for r in conn.execute("SELECT r.doc, j.job_id FROM responses r JOIN review_jobs j USING (job_id) WHERE r.run_id=?"
                          " AND j.candidate_id=? AND j.scope_id=? AND j.plan_version=? AND r.stale=0 ORDER BY j.round",
                          (run["run_id"], cand["candidate_id"], scope_id, run["plan_version"])):
        findings = {f["id"]: f for f in _findings(conn, root, job(conn, run["run_id"], r["job_id"]))}
        for x in json.loads(r["doc"])["responses"]:
            if x["status"] == "disputed" and x["finding_id"] in findings:
                f = findings[x["finding_id"]]
                grounds = x.get("evidence") or x.get("note") or "(no grounds given)"
                lines.append(f"- {r['job_id']}/{f['id']} [{f['severity']}] {f['criterion']} at {f['location']}: "
                             f"observed {f['observed']}. The author disputes it: {grounds}")
    return ("The author disputes these earlier findings on this same candidate. Judge each one yourself from the "
            "code and the evidence; report it again only if it still holds.\n" + "\n".join(lines) + "\n") if lines else None


def _job_spec(conn, root: Path, run_id: str, plan: dict, s: dict, role: str) -> dict:
    """What a job runs as, frozen at its creation: the worker uses only this (never the current
    routing or a mutable row field), and judges independence from it."""
    routing = _frozen_json(conn, root, run_id, f"routing-v{plan['plan_version']}.json")
    if role not in routing["roles"]:
        raise MaestroError(f"role {role!r} is not in the frozen routing", code="invalid_models", role=role)
    task = next(t for t in plan["tasks"] if t["task_id"] == s["scope_id"])
    owner = task["owner"]
    fake = routing.get("adapters_mode") != "real"
    return {"role": role, "reviewer": s["reviewer"], "owner": owner, "controller": task.get("controller"),
            "adapter": FakeAdapter.name if fake else routing["roles"][role]["adapter"],
            "role_cfg": {**routing["roles"][role], "role": role},
            "isolation": _isolation(conn, root, run_id, plan["plan_version"])}


def _insert_jobs(conn, root: Path, run_id: str, plan: dict, versions: tuple, candidate_id: str, round_: int,
                 specs) -> list[dict]:
    """Inside tx: one job per (slot, phase), at most once (the table's unique key). Returns the
    inserted jobs with their isolation record (packet, level, review records seen, frozen spec)."""
    ts, now, out = time.time(), store.now(), []
    for s, phase, level, role, packet_id, seen in specs:
        job_id = "j-" + uuid.uuid4().hex[:12]
        spec = _job_spec(conn, root, run_id, plan, s, role)
        cur = conn.execute("INSERT OR IGNORE INTO review_jobs (job_id, run_id, brief_version, plan_version, candidate_id,"
                           " round, scope_id, reviewer, review_slot_id, phase, role, level, packet_id, spec, state,"
                           " created_ts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)",
                           (job_id, run_id, versions[1], versions[0], candidate_id, round_, s["scope_id"],
                            s["reviewer"], s["slot_id"], phase, role, level, packet_id, canonical_json(spec).decode(),
                            ts, now, now))
        if cur.rowcount:
            out.append({"job_id": job_id, "slot_id": s["slot_id"], "scope_id": s["scope_id"], "phase": phase,
                        "level": level, "packet_id": packet_id, "reviews_seen": seen, "spec": spec})
    return out


# --- request a review ---------------------------------------------------------------------------

def _checkout(root: Path, run_id: str, cand: dict) -> Path:
    """A run-owned detached checkout of exactly the frozen candidate commit (discarded after use)."""
    d = _run_dir(root, run_id) / "validations" / cand["candidate_id"] / f"tree-{uuid.uuid4().hex[:8]}"
    d.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-q", "--detach", "--", str(d), cand["candidate_sha"])
    return d


def _discard(root: Path, tree: Path) -> None:
    git(root, "worktree", "remove", "--force", "--", str(tree))


METRICS_FILE = "metrics.json"
METRIC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # fullmatch; no dots: a document cites metrics.<name>
MAX_METRICS, MAX_METRIC_STR, MAX_METRICS_BYTES = 200, 200, 64 * 1024


def metrics_problem(doc) -> str | None:
    """`metrics.json` is a flat object {name: number | string}: names are identifiers, numbers finite,
    strings valid UTF-8."""
    if not isinstance(doc, dict):
        return "metrics.json must be a JSON object"
    if len(doc) > MAX_METRICS:
        return f"metrics.json has {len(doc)} entries, over {MAX_METRICS}"
    for k, v in doc.items():
        if not METRIC_NAME.fullmatch(k):
            return f"metric name {k!r} must match {METRIC_NAME.pattern}"
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            return f"metric {k}: value must be a number or a string"
        if isinstance(v, float) and not math.isfinite(v):
            return f"metric {k}: value must be finite"
        if isinstance(v, str):
            if len(v) > MAX_METRIC_STR:
                return f"metric {k}: string over {MAX_METRIC_STR} characters"
            try:
                v.encode("utf-8")
            except UnicodeEncodeError:
                return f"metric {k}: string is not valid UTF-8"
    return None


def _no_constant(c):
    raise ValueError(f"{c} is not a number")


def parse_metrics(data: bytes) -> tuple[dict | None, str | None]:
    """(metrics, None) or (None, why the bytes are no valid metrics.json)."""
    if len(data) > MAX_METRICS_BYTES:
        return None, f"metrics.json is over {MAX_METRICS_BYTES} bytes"
    try:
        doc = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError, RecursionError) as e:
        return None, f"metrics.json is not valid JSON: {str(e)[:200] or type(e).__name__}"
    why = metrics_problem(doc)
    return (None, why) if why else (doc, None)


def _output_files(out_dir: Path) -> list[str]:
    """Every regular file under `out_dir` (relative, links left out); OSError if a directory cannot be read."""
    def fail(e):
        raise e
    return [p.relative_to(out_dir).as_posix() for d, _, names in os.walk(out_dir, onerror=fail)
            for p in (Path(d) / n for n in names) if not p.is_symlink() and p.is_file()]


def collect_outputs(out_dir: Path, run_dir: Path) -> dict:
    """{outputs_dir, outputs: [{path, sha256, bytes}] sorted by path, metrics | metrics_problem} of a
    finished check, or {outputs_dir, outputs_problem} if the directory cannot be read completely. Only
    regular files count; links are never followed. metrics.json is validated from the bytes hashed."""
    rec = {"outputs_dir": str(out_dir.relative_to(run_dir))}
    if out_dir.is_symlink() or not out_dir.is_dir():
        return rec | {"outputs_problem": "the output directory was replaced (a link or not a directory)"}
    files, metrics_bytes = [], None
    try:
        for rel in _output_files(out_dir):
            h, size, keep = hashlib.sha256(), 0, rel == METRICS_FILE
            data = bytearray()
            with (out_dir / rel).open("rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
                    size += len(chunk)
                    if keep and len(data) <= MAX_METRICS_BYTES:
                        data += chunk
            files.append({"path": rel, "sha256": h.hexdigest(), "bytes": size})
            if keep:
                metrics_bytes = bytes(data)
    except OSError as e:
        return rec | {"outputs_problem": f"output files could not be read: {type(e).__name__}"}
    rec["outputs"] = sorted(files, key=lambda f: f["path"])
    if metrics_bytes is None:
        return rec
    doc, why = parse_metrics(metrics_bytes)
    return rec | ({"metrics_problem": why} if why else {"metrics": doc})


MAX_REPLICATES = 20


def reproduce_problem(rep, entry: dict) -> str | None:
    """`reproduce = {runs = N, tolerance = {metric = abs tolerance}}` (ADR-0024): 2 <= N <= 20, tolerances
    finite and >= 0 under metric names; needs `outputs = true` (the metrics come from metrics.json)."""
    if not isinstance(rep, dict) or not set(rep) <= {"runs", "tolerance"} or "runs" not in rep:
        return "reproduce must be a table with runs (and optional tolerance)"
    if type(rep["runs"]) is not int or not 2 <= rep["runs"] <= MAX_REPLICATES:
        return f"reproduce.runs must be an integer from 2 to {MAX_REPLICATES}"
    tol = rep.get("tolerance", {})
    if not isinstance(tol, dict) or not all(
            isinstance(k, str) and METRIC_NAME.fullmatch(k) and (type(v) is int or type(v) is float and math.isfinite(v))
            and v >= 0
            for k, v in tol.items()):
        return "reproduce.tolerance must map metric names to finite numbers >= 0"
    if entry.get("outputs") is not True:
        return "reproduce needs outputs = true"
    return None


def _number(v) -> bool:
    return type(v) in (int, float)


_EXACT = decimal.Context(prec=decimal.MAX_PREC, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _dec(v) -> decimal.Decimal:
    """A metric as written (a float's shortest repr), so 0.53 - 0.51 is 0.02 and big integers stay exact."""
    return decimal.Decimal(repr(v) if type(v) is float else v)


def _spread(values: list) -> tuple:
    """(spread as a JSON number, or its decimal string when no float can hold it; the exact Decimal)."""
    d = _EXACT.subtract(max(map(_dec, values)), min(map(_dec, values)))
    f = float(d)
    return (f if math.isfinite(f) else str(d)), d


def reproduction(recs: list[dict], tolerance: dict) -> list[dict]:
    """One row per metric any replicate reported: its values in replicate order (None: missing), the
    spread of numbers, the tolerance and whether it holds. A metric without a tolerance is recorded only
    (ok None); with one, every replicate must report it, numbers within it, strings equal."""
    names = sorted({k for r in recs for k in r.get("metrics", {})} | set(tolerance))
    rows = []
    for n in names:
        values = [r.get("metrics", {}).get(n) for r in recs]
        nums = all(_number(v) for v in values)
        spread, exact = _spread(values) if nums else (None, None)
        row = {"metric": n, "values": values, "spread": spread, "tolerance": tolerance.get(n), "ok": None}
        if n in tolerance:
            row["ok"] = exact <= _dec(tolerance[n]) if nums else \
                (None not in values and len({json.dumps(v) for v in values}) == 1)
            if row["ok"] is False and nums:
                row["spread_exact"] = str(exact)
        rows.append(row)
    return rows


RESERVED_ENV = ("MAESTRO_DATA_", "MAESTRO_REPLICATE", "MAESTRO_OUTPUT_DIR")  # never inherited by a check


def _run_once(root: Path, run_id: str, res: dict, cmd: list, entry: dict, tree: Path, log_dir: Path,
              replicate: int | None = None, extra_env: dict | None = None) -> dict:
    """One execution of a check command: its record (status, log, outputs and metrics)."""
    tag = f"{res['check']}-{uuid.uuid4().hex[:8]}"
    log = log_dir / f"{tag}.log"
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(RESERVED_ENV)},  # only this check's own
           "PYTHONDONTWRITEBYTECODE": "1", **(extra_env or {})}
    if replicate is not None:  # the command decides what it means (a seed, nothing)
        env["MAESTRO_REPLICATE"] = str(replicate)
        res = {**res, "replicate": replicate}
    out_dir = None
    if entry.get("outputs") and not entry.get("detached"):  # outside the checkout: the tree stays unchanged (ADR-0022)
        out_dir = log_dir / f"{tag}-out"
        out_dir.mkdir(parents=True)
        env["MAESTRO_OUTPUT_DIR"] = str(out_dir)
    if entry.get("detached"):  # its own checkout and record: a restarted drive reattaches (ADR-0026)
        return _run_detached(root, run_id, res, cmd, entry, log_dir, env)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=tree, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=entry.get("timeout_seconds", 600), env=env)
    except FileNotFoundError:
        return {**res, "status": "not_run", "reason": f"executable not found: {cmd[0]}"}
    except subprocess.TimeoutExpired as e:  # what it printed before it hung; outputs are incomplete, not hashed
        data = (e.stdout or b"") + b"\n--- stderr ---\n" + (e.stderr or b"")
        log.write_bytes(data)
        return {**res, "status": "failed", "reason": "timeout", "exit_code": None,
                "log": str(log.relative_to(_run_dir(root, run_id))), "log_sha256": sha256(data)}
    data = proc.stdout + b"\n--- stderr ---\n" + proc.stderr
    log.write_bytes(data)
    rec = {**res, "status": "passed" if proc.returncode == 0 else "failed",
           "exit_code": proc.returncode, "duration_s": round(time.monotonic() - t0, 3),
           "log": str(log.relative_to(_run_dir(root, run_id))), "log_sha256": sha256(data)}
    if out_dir is not None:
        rec |= collect_outputs(out_dir, _run_dir(root, run_id))
        if rec["status"] == "passed" and (rec.get("outputs_problem") or rec.get("metrics_problem")):
            rec |= {"status": "failed", "reason": "invalid_outputs" if rec.get("outputs_problem")
                    else "invalid_metrics"}
    return rec


# A detached check (ADR-0026). The wrapper leads a new session and process group; it starts the command only
# once it has recorded itself (pgid and leader start, the `pgid` record CLI attempts use), records the command
# (pid and start) too, waits for it and writes exit.json with the end time. Stdlib only, run with -I.
_DETACHED = """
import json, os, subprocess, sys, time
d, ps, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
def put(name, doc):
    tmp = os.path.join(d, name + '.tmp')
    with open(tmp, 'w') as f:
        json.dump(doc, f)
    os.replace(tmp, os.path.join(d, name))
def started(pid):
    return subprocess.run([ps, '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
me = started(os.getpid())
if not me:
    put('exit.json', {'exit_code': None, 'error': 'no leader start time', 'ended_at': time.time()})
    sys.exit(125)
put('pgid', {'pgid': os.getpgid(0), 'leader_start': me, 'attempt_id': os.path.basename(d)})
try:
    with open(os.path.join(d, 'stdout'), 'wb') as o, open(os.path.join(d, 'stderr'), 'wb') as e:
        p = subprocess.Popen(argv, cwd=os.path.join(d, 'tree'), stdin=subprocess.DEVNULL, stdout=o, stderr=e)
        put('child', {'pid': p.pid, 'start': started(p.pid)})
        code = p.wait()
    put('exit.json', {'exit_code': code, 'ended_at': time.time()})
except OSError as e:
    put('exit.json', {'exit_code': None, 'error': type(e).__name__, 'ended_at': time.time()})
"""
DETACHED, READ = "-detached-", "-read-"
DETACHED_POLL_S, DETACHED_LAUNCH_S = 0.5, 10.0


def _detached_key(res: dict, cmd: list, entry: dict, env_extra: dict) -> str:
    """Same candidate, command, check settings (frozen data hashes included), replicate and data paths:
    the same detached check, so a restarted drive reattaches to it instead of starting another."""
    return sha256(canonical_json({"candidate": res["candidate_sha"], "cmd": cmd, "entry": entry,
                                  "replicate": res.get("replicate"), "env": env_extra}))[:16]


def _detached_alive(d: Path) -> int | None:
    """The process group of the check in `d` while any of it runs (the recorded leader, or the command it
    started, which outlives a killed wrapper), else None."""
    try:
        pgid = int(json.loads((d / adapter_base.PGID_FILE).read_text())["pgid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if adapter_base.record_state(d / adapter_base.PGID_FILE) == "alive":
        return pgid
    try:
        child = json.loads((d / "child").read_text())
        pid = int(child["pid"])
        if child.get("start") and adapter_base._start_time(pid) == child["start"] and os.getpgid(pid) == pgid:
            return pgid
    except (OSError, ValueError, TypeError, KeyError):  # ProcessLookupError is an OSError
        pass
    return None


def _stop_detached(d: Path, wait_s: float = 10.0) -> bool:
    """Kill the check's process group while any of it runs; True once none of it does (bounded wait)."""
    end = time.time() + wait_s
    while (pgid := _detached_alive(d)) is not None:
        adapter_base._kill_group(pgid)
        if time.time() > end:
            return False
        time.sleep(0.05)
    return True


def _drop_tree(root: Path, d: Path) -> None:
    if (d / "tree").exists():
        try:
            _discard(root, d / "tree")
        except MaestroError:
            shutil.rmtree(d / "tree", ignore_errors=True)
    git(root, "worktree", "prune")


def _drop_detached(root: Path, d: Path) -> None:
    _drop_tree(root, d)
    shutil.rmtree(d, ignore_errors=True)


def _run_closed(root: Path, run_id: str) -> bool:
    conn = store.connect(root / ".maestro")
    try:
        return store.get_run(conn, run_id)["state"] in TERMINAL
    finally:
        conn.close()


def _run_detached(root: Path, run_id: str, res: dict, cmd: list, entry: dict, log_dir: Path, env: dict) -> dict:
    """Start the check in its own process group and checkout, or reattach to the one a stopped drive left
    (still running: wait; finished: read). One caller per check at a time (a lock): a concurrent caller waits,
    then reuses a passed result. A passed result is reused by later validations of the same candidate and
    settings; any other result is read once and the check runs again next time."""
    import fcntl  # late: POSIX only, like process groups
    extra = {k: v for k, v in env.items() if k.startswith("MAESTRO_DATA_") or k == "MAESTRO_REPLICATE"}
    d = log_dir / f"{res['check']}{DETACHED}{_detached_key(res, cmd, entry, extra)}"
    log_dir.mkdir(parents=True, exist_ok=True)
    with open(log_dir / f".{d.name}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for prev in sorted(log_dir.glob(f"{d.name}{READ}*/record.json")):
            try:
                rec, at = json.loads(prev.read_text()), prev.parent.relative_to(_run_dir(root, run_id))
                same = (rec["check"], rec.get("replicate")) == (res["check"], res.get("replicate")) \
                    and rec["log"] == str(at / "check.log") and rec.get("outputs_dir") in (None, str(at / "out"))
                if same and not _record_problems(_run_dir(root, run_id), rec, res["candidate_sha"],
                                                 {k: v for k, v in entry.items() if k != "reproduce"}):  # one replicate
                    return rec
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                continue  # a damaged record is no result: the check runs again
        return _detached_locked(root, run_id, res, cmd, entry, d, env)


def _detached_locked(root: Path, run_id: str, res: dict, cmd: list, entry: dict, d: Path, env: dict) -> dict:
    done, started = d / "exit.json", d / "started.json"
    timeout = entry.get("timeout_seconds", 600)
    proc = None
    if d.exists() and not done.exists():  # a stopped drive left it: running (or still recording itself), or lost
        until = time.time() + DETACHED_LAUNCH_S
        while not (d / adapter_base.PGID_FILE).exists() and not done.exists() and time.time() < until:
            time.sleep(DETACHED_POLL_S)
        if _detached_alive(d) is None and not done.exists():
            _drop_detached(root, d)
    if not d.exists():
        if _run_closed(root, run_id):
            return {**res, "status": "not_run", "reason": "run_closed"}
        for other in d.parent.glob(f"{res['check']}{DETACHED}*"):  # this check under settings that changed
            if other.is_dir() and READ not in other.name and other != d:
                _stop_detached(other)
                _drop_tree(root, other)
        d.mkdir(parents=True)
        git(root, "worktree", "add", "-q", "--detach", "--", str(d / "tree"), res["candidate_sha"])
        if entry.get("outputs"):
            (d / "out").mkdir()
            env = {**env, "MAESTRO_OUTPUT_DIR": str(d / "out")}
        started.write_text(json.dumps({"started_at": time.time()}))
        try:
            proc = subprocess.Popen([sys.executable, "-I", "-c", _DETACHED, str(d), adapter_base._ps(), *cmd],
                                    cwd=d / "tree", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
        except OSError as e:
            _drop_detached(root, d)
            return {**res, "status": "not_run", "reason": f"could not start the detached check: {e}"}
    t0 = json.loads(started.read_text())["started_at"]
    end = None
    while not done.exists():
        if _run_closed(root, run_id):  # cancelled meanwhile: stop it, start nothing more
            _stop_detached(d)
            if proc is not None:
                proc.wait()
            _drop_tree(root, d)
            return {**res, "status": "not_run", "reason": "run_closed"}
        gone = proc.poll() is not None if proc is not None else _detached_alive(d) is None
        if gone and not done.exists():  # killed from outside, or the machine restarted: never a code problem
            _stop_detached(d)  # the command may outlive its wrapper
            _drop_detached(root, d)
            return {**res, "status": "not_run", "reason": "detached_lost"}
        if time.time() - t0 > timeout:
            if proc is not None:
                adapter_base._kill_group(proc.pid)  # our child, not reaped yet: its pid is still the group's
            _stop_detached(d)
            if proc is not None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            end = {"exit_code": None, "timeout": True, "ended_at": time.time()}
            break
        time.sleep(DETACHED_POLL_S)
    if proc is not None and end is None:
        proc.wait()
    end = end or json.loads(done.read_text())
    if end.get("exit_code") is None and not end.get("timeout"):
        _drop_detached(root, d)
        why = f"executable not found: {cmd[0]}" if end.get("error") == "FileNotFoundError" \
            else f"the detached check could not start: {end.get('error')}"
        return {**res, "status": "not_run", "reason": why}
    if not end.get("timeout") and end.get("ended_at", t0) - t0 > timeout:  # ended, but after its deadline
        end = {"exit_code": None, "timeout": True, "ended_at": end["ended_at"]}
    return _detached_finish(root, run_id, res, entry, d, t0, end)


def _detached_finish(root: Path, run_id: str, res: dict, entry: dict, d: Path, t0: float, end: dict) -> dict:
    """Read a finished check: its checkout state (kept in verify.json before the checkout goes, so a drive
    that dies here can finish later), log, outputs; then rename the directory and keep the record."""
    verify = d / "verify.json"
    if (d / "tree").exists():
        verify.write_text(json.dumps({"head": git(d / "tree", "rev-parse", "HEAD").strip(),
                                      "changes": workspace.uncommitted(d / "tree")}))
        _drop_tree(root, d)
    state = json.loads(verify.read_text()) if verify.exists() else None
    final = d.with_name(f"{d.name}{READ}{uuid.uuid4().hex[:8]}")
    d.rename(final)
    (final / adapter_base.PGID_FILE).unlink(missing_ok=True)
    read = lambda name: (final / name).read_bytes() if (final / name).exists() else b""  # noqa: E731
    data = read("stdout") + b"\n--- stderr ---\n" + read("stderr")
    (final / "check.log").write_bytes(data)
    run_dir = _run_dir(root, run_id)
    rec = {**res, "status": "passed" if end["exit_code"] == 0 else "failed", "exit_code": end["exit_code"],
           "detached": True, "duration_s": round(end.get("ended_at", time.time()) - t0, 3),
           "log": str((final / "check.log").relative_to(run_dir)), "log_sha256": sha256(data)}
    if end.get("timeout"):  # its partial log is kept; outputs are incomplete, never hashed
        rec["reason"] = "timeout"
    elif entry.get("outputs"):
        rec |= collect_outputs(final / "out", run_dir)
        if rec["status"] == "passed" and (rec.get("outputs_problem") or rec.get("metrics_problem")):
            rec |= {"status": "failed", "reason": "invalid_outputs" if rec.get("outputs_problem")
                    else "invalid_metrics"}
    if state is None or state["head"] != res["candidate_sha"] or state["changes"]:  # not the lead's to fix
        rec |= {"status": "failed", "reason": "tree_modified",
                "tree_modified": state or {"head": None, "changes": []}}
    (final / "record.json").write_text(json.dumps(rec))
    return rec


def kill_detached(root: Path, run_id: str) -> int:
    """Stop every detached check of the run that still runs and remove its checkout (its logs stay).
    Returns how many were running."""
    n = 0
    for d in sorted((_run_dir(root, run_id) / "validations").glob(f"*/*{DETACHED}*")):
        if not d.is_dir() or READ in d.name:
            continue
        until = time.time() + DETACHED_LAUNCH_S  # a wrapper may still be recording itself
        while (d / "started.json").exists() and not (d / adapter_base.PGID_FILE).exists() \
                and not (d / "exit.json").exists() and time.time() < until:
            time.sleep(0.05)
        if _detached_alive(d) is not None:
            _stop_detached(d)
            n += 1
        _drop_tree(root, d)
    return n


def compute_budget(root: Path) -> float | None:
    """`[compute] budget_seconds`: a check whose worst case (timeout_seconds x runs) is longer needs a
    person's approval before it runs (ADR-0026). None: no budget."""
    c = config(root).get("compute")
    if c is None:
        return None
    if not isinstance(c, dict) or set(c) != {"budget_seconds"} or isinstance(c["budget_seconds"], bool) \
            or not isinstance(c["budget_seconds"], (int, float)) or not math.isfinite(c["budget_seconds"]) \
            or c["budget_seconds"] <= 0:
        raise MaestroError("[compute] has exactly budget_seconds, a positive number", code="invalid_config")
    return float(c["budget_seconds"])


def compute_approved(conn, run_id: str) -> bool:
    return _extra(conn, run_id, "approve_compute") > 0


def checks_evidence(checks: list[dict]) -> str:
    """The reviewers' checks.json: indented, or compact when a check has replicates (its tables are long)."""
    return json.dumps(checks, indent=None if any("replicates" in c for c in checks) else 2) + "\n"


REPLICATE_KEYS = ("replicate", "status", "reason", "exit_code", "duration_s", "log", "log_sha256", "outputs_dir",
                  "outputs", "outputs_problem", "metrics", "metrics_problem")


def _reproduced(root, run_id, res, cmd, entry, tree, log_dir, extra_env=None, used=()) -> dict:
    """Run the command `runs` times (MAESTRO_REPLICATE=1..N). The record is the first failed replicate's, or
    the first one's, with every replicate and the reproduction table; a metric outside its tolerance fails
    the check with reason not_reproducible (ADR-0024)."""
    rep = entry["reproduce"]
    recs = []
    for k in range(1, rep["runs"] + 1):
        recs.append(_run_once(root, run_id, res, cmd, entry, tree, log_dir, replicate=k, extra_env=extra_env))
        if recs[-1]["status"] != "passed":  # a replicate that failed or could not run ends the series
            break
        if k < rep["runs"] and (git(tree, "rev-parse", "HEAD").strip() != res["candidate_sha"]
                                or workspace.uncommitted(tree) or _data_moved(root, used)):
            break  # the next replicate would read changed inputs; _run_checks records tree_modified/data_modified
    bad = next((r for r in recs if r["status"] != "passed"), None)
    rec = {**(bad or recs[0]), "replicates": [{k: r[k] for k in REPLICATE_KEYS if k in r and (k != "metrics" or bad)}
                                              for r in recs]}
    if bad:
        return rec
    rec["reproduction"] = rows = reproduction(recs, rep.get("tolerance", {}))
    if off := [r for r in rows if r["ok"] is False]:
        rec |= {"status": "failed", "reason": "not_reproducible", "reproduce_problem": "; ".join(
            f"{r['metric']} " + (f"spread {r['spread_exact']} > tolerance {r['tolerance']!r}" if r["spread"] is not None
                                 else "missing or different across replicates") for r in off[:10])}
    return rec


_DIGESTS: dict = {}  # file digests of this process, by path and unchanged metadata (data._file_sha)
HEX64 = re.compile(r"[0-9a-f]{64}")


def recorded_checks(results) -> list | None:
    """The check records of a stored validation, or None if they cannot be read."""
    try:
        checks = json.loads(results) if isinstance(results, str) else None
    except (ValueError, RecursionError):
        return None
    return checks if isinstance(checks, list) and all(isinstance(c, dict) for c in checks) else None


def _file_id(run_dir: Path, rel: str):
    """What tells a file or directory apart whatever its spelling or hard links; the text if it is not there."""
    try:
        st = os.stat(run_dir / rel)
        return st.st_dev, st.st_ino
    except (OSError, ValueError):
        return rel


def _record_problems(run_dir: Path, rec: dict, candidate_sha: str, entry: dict, read: bool = True) -> list[dict]:
    """Why one check record is not intact evidence that the check passed for `candidate_sha` ([] if it is):
    its status, exit code and commit, the configured number of replicates (`entry`: the check's config, {} if
    it is no longer known), each with files of its own; every log and output it names, with no output left out;
    and its metrics and reproduction table, which are worked out again from the metrics.json files. Every runtime
    with this state schema records all of it.
    `read` False: a file whose digest is not known yet counts as changed instead of being hashed here."""
    out, base = [], Path(os.path.realpath(run_dir))

    def bad(reason, r=rec, **kw):
        out.append({"check": rec.get("check"), "reason": reason, **kw,
                    **({"replicate": r["replicate"]} if r is not rec and "replicate" in r else {})})

    def look(r, kind, rel, digest, size=None):
        """The file at `rel` if it holds the recorded bytes."""
        if not isinstance(rel, str) or not isinstance(digest, str) or not HEX64.fullmatch(digest) \
                or kind == "output" and type(size) is not int:
            return bad(f"{kind}_unrecorded", r)
        try:
            p = Path(os.path.realpath(run_dir / rel))  # Path.resolve() raises on a link loop before 3.13
            if p != base / rel or base not in p.parents or not p.is_file():  # no links, nothing outside the run
                return bad(f"{kind}_missing", r, path=rel)
            if size is not None and p.stat().st_size != size:
                return bad(f"{kind}_changed", r, path=rel)
            got = data_registry._file_sha(p, _DIGESTS, read)
            if got is None and not os.access(p, os.R_OK):
                return bad(f"{kind}_unreadable", r, path=rel)
        except (OSError, ValueError):
            return bad(f"{kind}_unreadable", r, path=rel)
        return p if got == digest else bad(f"{kind}_changed", r, path=rel)

    if rec.get("candidate_sha") != candidate_sha:
        bad("candidate_sha_mismatch", found=rec.get("candidate_sha"))
    want, reps = (entry.get("reproduce") or {}).get("runs"), rec.get("replicates")
    if want or reps is not None:
        if not isinstance(reps, list) or not reps or len(reps) != (want or len(reps)) \
                or any(not isinstance(r, dict) or r.get("replicate") != k for k, r in enumerate(reps, 1)):
            bad("replicates_incomplete", expected=want, found=len(reps) if isinstance(reps, list) else 0)
            return out
    for r in [rec, *(reps or [])]:
        if r.get("status") != "passed":
            bad("not_passed", r)
        elif type(r.get("exit_code")) is not int or r["exit_code"] != 0:
            bad("exit_code", r, found=r.get("exit_code"))
    if out:
        return out
    if reps and any(rec.get(k) != reps[0].get(k) for k in REPLICATE_KEYS if k != "metrics"):
        bad("replicates_inconsistent")  # the record is its first replicate's
    for k in ("log", "outputs_dir"):  # each replicate is a run of its own: another number on the same files is none
        at = [_file_id(run_dir, r[k]) for r in reps or [] if isinstance(r.get(k), str)]
        if len(set(at)) < len(at):
            bad("replicates_not_independent", shared=k)
    measured = []
    for r in reps or [rec]:
        look(r, "log", r.get("log"), r.get("log_sha256"))
        found = {}
        if entry.get("outputs") or "outputs_dir" in r or "outputs" in r:
            if not isinstance(r.get("outputs_dir"), str) or not isinstance(r.get("outputs"), list) \
                    or not all(isinstance(o, dict) and isinstance(o.get("path"), str) for o in r["outputs"]):
                bad("output_unrecorded", r)
                continue
            listed = {o["path"] for o in r["outputs"]}
            try:
                d = Path(os.path.realpath(run_dir / r["outputs_dir"]))
                if d != base / r["outputs_dir"] or base not in d.parents or not d.is_dir():
                    bad("output_missing", r, path=r["outputs_dir"])
                elif len(listed) < len(r["outputs"]) or any(  # Finder's own file is no output
                        f not in listed and Path(f).name != ".DS_Store" for f in _output_files(d)):
                    bad("outputs_incomplete", r)
            except (OSError, ValueError):
                bad("output_unreadable", r, path=r["outputs_dir"])
            for o in r["outputs"]:
                p = look(r, "output", f"{r['outputs_dir']}/{o['path']}", o.get("sha256"), o.get("bytes"))
                if p is not None and o["path"] == METRICS_FILE:
                    try:
                        with p.open("rb") as f:  # a passed check's metrics.json is at most this long
                            doc, why = parse_metrics(f.read(MAX_METRICS_BYTES + 1))
                    except OSError:
                        doc, why = None, "unreadable"
                    if why:
                        bad("metrics_invalid", r)
                    found = {"metrics": doc}
        measured.append(found)
    if out:
        return out
    same = lambda a, b: json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)  # noqa: E731  1 is not 1.0
    if not same(rec.get("metrics"), measured[0].get("metrics")):
        bad("metrics_mismatch")
    elif reps:
        rows = rec.get("reproduction")
        tolerance = entry["reproduce"].get("tolerance", {}) if want else \
            {x["metric"]: x["tolerance"] for x in rows or [] if x["tolerance"] is not None}
        again = reproduction(measured, tolerance)
        if not same(rows, again):
            bad("reproduction_mismatch")
        elif any(x["ok"] is False for x in again):
            bad("not_reproducible")
    return out


def _stored_problems(conn, run_id: str, val) -> list[dict]:
    """Why the stored results of a validation row are not what was recorded ([] if nothing says so)."""
    if recorded_checks(val["results"]) is None:
        return [{"reason": "record_invalid"}]
    said = conn.execute("SELECT json_extract(payload, '$.results_sha256') FROM events WHERE run_id=? AND"
                        " type='validation_recorded' AND json_extract(payload, '$.validation_id')=?",
                        (run_id, val["id"])).fetchone()  # none for a validation an older runtime recorded
    return [{"reason": "record_changed"}] if said and said[0] != sha256(val["results"].encode("utf-8")) else []


def evidence_shown(root: Path, conn, run_id: str, plan: dict, candidate_sha: str, val, read=None) -> tuple[list, list]:
    """(check records, []) of validation `val` for a reviewer, a specialist or a report, or ([], why not) if it
    is damaged: its values are then shown to nobody. The reasons carry no text of the damaged record. A failed
    validation is evidence of nothing: its stored record is checked, and that it does say something failed."""
    try:
        problems = [{"reason": "no_validation"}] if val is None else _stored_problems(conn, run_id, val)
        if not problems and (val["passed"] or all(c.get("status") == "passed" for c in recorded_checks(val["results"]))):
            problems = evidence_problems(root, conn, run_id, plan, candidate_sha, val, read=read)
    except MaestroError as e:  # e.g. the check settings cannot be read now
        problems = [{"reason": "not_checked", "detail": e.code}]
    if not problems:
        return recorded_checks(val["results"]), []
    known = plan["integration"]["checks"]
    keys = ("check", "reason", "replicate", "detail")
    return [], [{k: p[k] for k in keys if k in p and (k != "check" or p[k] in known)} for p in problems]


def evidence_problems(root: Path, conn, run_id: str, plan: dict, candidate_sha: str, val, checks_cfg=None,
                      read=None) -> list[dict]:
    """Why the recorded validation `val` (a row, or None) cannot stand as the execution evidence of
    `candidate_sha` ([] if it can), from the records and files alone, never from what a reviewer wrote
    (ADR-0027). Damage of any kind is a problem in this list, never an exception. Inside a transaction no
    file is hashed (the write lock is held) unless `read`: `evaluating` hashed them just before, and a file that
    has other metadata since then counts as changed."""
    if val is None:
        return [{"reason": "no_validation"}]
    from . import integration  # late: integration imports this module
    checks, out = recorded_checks(val["results"]), _stored_problems(conn, run_id, val)
    if checks is None:
        return out
    cfg = integration.checks_snapshot(root, plan)[0] if checks_cfg is None else checks_cfg
    if val["checks_sha256"] != sha256(canonical_json(cfg)):
        cfg = {}  # it ran under another config: judged by what the record itself says
    seen = {c.get("check") for c in checks if isinstance(c.get("check"), str)}
    out += [{"check": cid, "reason": "check_missing"} for cid in plan["integration"]["checks"] if cid not in seen]
    for c in checks:
        try:
            entry = cfg.get(c.get("check"))
            out += _record_problems(_run_dir(root, run_id), c, candidate_sha, entry if isinstance(entry, dict) else {},
                                    read=not conn.in_transaction if read is None else read)
        except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError) as e:  # a shape nobody wrote
            out.append({"check": str(c.get("check")), "reason": "record_invalid", "detail": type(e).__name__})
    return out or ([] if val["passed"] else [{"reason": "not_passed"}])


def _validation_of(conn, run_id: str, candidate_id: str):
    """The validation the candidate's newest review round started with: its later phases, the completion and the
    reports use that one, never a newer record made under other check settings. Without a round (or if the
    validation after it failed) the newest one. A round an older runtime started names none: the newest passed
    one, or None if the candidate passed under more than one setting (nobody can say which one it was)."""
    rows = conn.execute("SELECT id, passed, checks_sha256, results FROM validations WHERE run_id=? AND candidate_id=?"
                        " AND passed IS NOT NULL ORDER BY id DESC", (run_id, candidate_id)).fetchall()
    ev = conn.execute("SELECT type, json_extract(payload, '$.validation_id') FROM events WHERE run_id=? AND type IN"
                      " ('validation_passed','validation_failed') AND json_extract(payload, '$.candidate_id')=?"
                      " ORDER BY seq DESC LIMIT 1", (run_id, candidate_id)).fetchone()
    if ev and ev[1] is not None:
        return next((r for r in rows if r["id"] == ev[1]), None)
    if ev and ev[0] == "validation_passed":
        rows = [r for r in rows if r["passed"]] or rows
        if len({r["checks_sha256"] for r in rows}) > 1:
            return None
    return rows[0] if rows else None


@contextmanager
def evaluating(root: Path, conn, run_id: str):
    """store.tx for a transaction that may end in `_evaluate`: the evidence it will judge is hashed first, so
    the write lock is never held while a big file is read."""
    run = store.get_run(conn, run_id)
    if run["plan_version"] and run["state"] not in TERMINAL and (
            "responding" in (run["state"], run["resume_state"]) or conn.execute(  # else nothing is judged yet
                "SELECT 1 FROM responses JOIN review_jobs j USING (job_id) WHERE j.run_id=? AND stale=0 AND j.round="
                "(SELECT MAX(round) FROM review_jobs WHERE run_id=? AND plan_version=j.plan_version) AND"
                " j.plan_version=?", (run_id, run_id, run["plan_version"])).fetchone()):
        try:
            plan = plan_of(conn, root, run)
            if cand := latest_candidate(conn, run_id, run["plan_version"], review_task(plan)):
                evidence_problems(root, conn, run_id, plan, cand["candidate_sha"],
                                  _validation_of(conn, run_id, cand["candidate_id"]))
        except MaestroError:
            pass  # the transaction meets the same problem and reports it
        from . import specialists  # late: it imports this module
        specialists.hash_gates(root, conn, run)  # required documents may cite other candidates' evidence
    with store.tx(conn):
        yield


def _data_ready(root: Path, entry: dict) -> tuple[list[dict], dict | None]:
    """([{id, path, sha256, sensitivity}] the check reads, None) or ([], why it cannot run)."""
    try:
        ids = data_registry.used_ids(entry)
    except MaestroError as e:
        return [], {"reason": str(e)}
    frozen = entry.get("data_frozen") or {}
    if missing := [i for i in ids if not frozen.get(i)]:
        return [], {"reason": f"data not frozen at submit: {missing}"}
    used = [{"id": i, **frozen[i]} for i in ids]
    for d in used:
        try:
            got = data_registry.current(root, d)
        except MaestroError as e:
            return [], {"reason": "data_unreadable", "data_id": d["id"], "detail": str(e)}
        if got != d["sha256"]:
            return [], {"reason": "data_changed", "data_id": d["id"], "registered": d["sha256"], "current": got}
    return used, None


def data_unchanged(root: Path, checks_cfg: dict) -> bool:
    """Every check's registered data still has its frozen hash (True when no check reads data)."""
    return all(not _data_ready(root, e)[1] for e in checks_cfg.values() if isinstance(e, dict) and "data" in e)


def _data_moved(root: Path, used: list[dict]) -> list[str]:
    """Ids whose data no longer has its frozen hash after the check ran (or cannot be read)."""
    out = []
    for d in used:
        try:
            if data_registry.current(root, d) != d["sha256"]:
                out.append(d["id"])
        except MaestroError:
            out.append(d["id"])
    return out


def _run_checks(root: Path, run_id: str, cand: dict, check_ids, tree: Path, checks_cfg: dict | None = None,
                approved: bool = False) -> list[dict]:
    """Run registered checks in `tree` (the frozen checkout), then verify the tree is unchanged.
    `checks_cfg` is a snapshot of `[checks]` (whose hash the caller records); default: read now."""
    if not check_ids:
        return [{"check": None, "candidate_sha": cand["candidate_sha"], "status": "not_run",
                 "reason": "the plan registers no checks"}]
    cfg = config(root).get("checks", {}) if checks_cfg is None else checks_cfg
    log_dir = _run_dir(root, run_id) / "validations" / cand["candidate_id"]
    out = []
    for cid in check_ids:
        entry = cfg.get(cid) if isinstance(cfg.get(cid), dict) else {}
        cmd = entry.get("command")
        res = {"check": cid, "candidate_sha": cand["candidate_sha"], "command": cmd}
        if not cmd:
            out.append({**res, "status": "not_run", "reason": "no command registered"})
            continue
        if not isinstance(cmd, list) or not all(isinstance(c, str) for c in cmd):
            out.append({**res, "status": "not_run", "reason": "command must be a list of strings"})
            continue
        if type(entry.get("outputs", False)) is not bool:
            out.append({**res, "status": "not_run", "reason": "outputs must be true or false"})
            continue
        if "reproduce" in entry and (why := reproduce_problem(entry["reproduce"], entry)):
            out.append({**res, "status": "not_run", "reason": why})
            continue
        if type(entry.get("detached", False)) is not bool:
            out.append({**res, "status": "not_run", "reason": "detached must be true or false"})
            continue
        t = entry.get("timeout_seconds", 600)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
            out.append({**res, "status": "not_run", "reason": "timeout_seconds must be a positive number"})
            continue
        budget = compute_budget(root)
        cost = entry.get("timeout_seconds", 600) * (entry["reproduce"]["runs"] if "reproduce" in entry else 1)
        if budget is not None and cost > budget and not approved:  # before it runs (ADR-0026)
            out.append({**res, "status": "not_run", "reason": "compute_budget", "cost_seconds": cost,
                        "budget_seconds": budget})
            continue
        used, env = [], {}
        if "data" in entry:  # the registered data it reads still has its frozen hash (ADR-0025)
            used, why = _data_ready(root, entry)
            if why:
                out.append({**res, "status": "not_run", **why})
                continue
            env = {data_registry.env_name(d["id"]): d["path"] for d in used}
            res = {**res, "data": [{k: d[k] for k in ("id", "sha256", "sensitivity")} for d in used]} | (
                {"private_data": True} if any(d["sensitivity"] == "private" for d in used) else {})
        rec = _reproduced(root, run_id, res, cmd, entry, tree, log_dir, env, used) if "reproduce" in entry else \
            _run_once(root, run_id, res, cmd, entry, tree, log_dir, extra_env=env)
        if used and (moved := _data_moved(root, used)) and rec["status"] in ("passed", "failed"):
            rec |= {"status": "failed", "reason": "data_modified", "data_modified": moved}
        out.append(rec)
        if tm := rec.get("tree_modified"):  # a detached check changed its own checkout: never the lead's fix
            out.append({"check": None, "candidate_sha": cand["candidate_sha"], "status": "failed",
                        "reason": "tree_modified", **tm})
    head = git(tree, "rev-parse", "HEAD").strip()
    changed = workspace.uncommitted(tree)
    if head != cand["candidate_sha"] or changed:
        out.append({"check": None, "candidate_sha": cand["candidate_sha"], "status": "failed",
                    "reason": "tree_modified", "head": head, "changes": changed})
    return out


def _memory(conn, root: Path, run, *, role, level, destination, task_id, job_id, query):
    if packets.LEVELS.index(level) < 2:
        return None
    snap = memory_bridge.take_snapshot(conn, root, run["run_id"])
    provider, _ = memory_bridge.load_provider(root, run["project_id"], run["base_sha"])
    return memory_bridge.retrieve(root, provider, snap, role=role, level=level, destination=destination,
                                  run_id=run["run_id"], task_id=task_id, job_id=job_id,
                                  purpose=f"{role} context", query=query)


def _pinned(conn, run_id: str, versions: tuple, states=("validating",), cand: dict | None = None, guard=None):
    """Inside tx: the run must still be on the versions (and in a state) this request started with;
    with `cand`, that candidate must still be its task's latest; `guard()` re-checks anything else
    (mode C: ready inputs and the integration HEAD) and raises if it changed."""
    run = store.get_run(conn, run_id)
    if (run["plan_version"], run["brief_version"]) != versions or run["state"] not in states:
        raise MaestroError(f"run changed concurrently (state {run['state']}, plan v{run['plan_version']}); retry",
                           code="version_conflict", state=run["state"], plan_version=run["plan_version"])
    if cand is not None:
        latest = latest_candidate(conn, run_id, versions[0], cand["task_id"])
        if latest is None or latest["candidate_id"] != cand["candidate_id"]:
            raise MaestroError("a newer candidate was submitted meanwhile; this request is superseded",
                               code="version_conflict", candidate_id=cand["candidate_id"],
                               latest=latest and latest["candidate_id"])
    if guard is not None:
        guard()
    return run


def _validation_failed(root: Path, conn, run_id: str, versions: tuple, payload: dict, cand: dict, guard=None,
                       record=None) -> dict:
    with store.tx(conn):
        _pinned(conn, run_id, versions)
        if held := hold_recovery(root, conn, run_id):  # nobody is called for a failure beside a moved worktree
            return held
        _pinned(conn, run_id, versions, cand=cand, guard=guard)
        if record:  # the failed result lands with the transition, or not at all (it owes the lead a fix call)
            record()
        store.apply_transition(conn, run_id, "validation_failed", payload)
    return {"run_id": run_id, "state": "implementing", "job_id": None, **payload,
            "next_command": f"{FLOW} review {run_id}"}


def request_review(root: Path, conn, run_id: str) -> dict:
    """`flow review ID` (A/B). The plan/brief versions read here are pinned: every later
    transaction re-checks them, so a stale request never schedules under a newer plan."""
    run = store.get_run(conn, run_id)
    versions = (run["plan_version"], run["brief_version"])
    plan = plan_of(conn, root, run)
    if plan["mode"] == "parallel":
        from . import integration  # late: integration imports this module
        return integration.request_review(root, conn, run_id)
    task = lead_task(plan)
    state = run["state"]
    current = round_jobs(conn, run_id, run["plan_version"])
    if state not in ("implementing", "validating"):
        if current:  # same request -> the job already started
            return _jobs_out(run_id, store.get_run(conn, run_id)["state"], current, existing=True)
        raise MaestroError(f"review needs an implementing run (state {state})", code="invalid_state",
                           state=state, next_command=next_command(conn, run_id))
    slots = review_routing.required_slots(plan)
    _check_roles(conn, root, run, [f"{s['reviewer']}_reviewer" for s in slots])
    wt = root / ".maestro" / "worktrees" / run_id / task["task_id"]
    if held := hold_recovery(root, conn, run_id):
        return held
    if not wt.is_dir():
        raise MaestroError("the lead has no worktree yet", code="no_worktree",
                           next_command=f"{FLOW} context {run_id} --task {task['task_id']}")
    from . import integration  # late
    integration.check_delegations(root, conn, run_id, task["task_id"], wt)
    rd = _run_dir(root, run_id)
    frozen = workspace.freeze_candidate(root, rd, run_id, task["task_id"], run["base_sha"], wt,
                                        task["owned_paths"], plan_version=versions[0])  # out-of-scope -> paths, no job
    cand = frozen["candidate"]
    if held := hold_recovery(root, conn, run_id, cand):  # a commit that landed since
        return held
    with store.tx(conn):
        cur = _pinned(conn, run_id, versions, ("implementing", "validating"))
        record_candidate(conn, run_id, versions[0], task["task_id"], run["base_sha"], frozen)
        if cur["state"] == "implementing":
            store.apply_transition(conn, run_id, "candidates_submitted",
                                   {"task_id": task["task_id"], "candidate_id": cand["candidate_id"],
                                    "candidate_sha": cand["candidate_sha"]})
    # Checks and packet read only a run-owned checkout of the frozen commit, never the lead worktree.
    tree = _checkout(root, run_id, cand)
    try:
        return _validate_and_schedule(root, conn, run, versions, plan, slots, cand, tree)
    finally:
        _discard(root, tree)


def _used(conn, run_id: str, plan_version: int) -> tuple[int, int]:
    """(rounds, review calls) used so far under this plan version."""
    return tuple(conn.execute("SELECT COALESCE(MAX(round), 0), COUNT(*) FROM review_jobs WHERE run_id=? AND plan_version=?",
                        (run_id, plan_version)).fetchone())


def _validate_and_schedule(root, conn, run, versions, plan, slots, cand, tree, guard=None, checks_cfg=None) -> dict:
    """Checks, budget and the initial jobs. Every transaction that schedules or parks the run
    re-checks that `cand` is still current (`_pinned` with cand and guard)."""
    run_id = run["run_id"]
    if checks_cfg is None:
        from . import integration  # late: integration imports this module
        checks_cfg, _ = integration.checks_snapshot(root, plan)
    ck = sha256(canonical_json(checks_cfg))
    with store.tx(conn):  # one validation of a candidate at a time: a concurrent request waits for its result
        _pinned(conn, run_id, versions)
        busy = conn.execute("SELECT pid FROM validations WHERE run_id=? AND candidate_id=? AND pid IS NOT NULL",
                            (run_id, cand["candidate_id"])).fetchall()
        if any(_alive(r["pid"]) for r in busy):  # its checks and scheduling run until it releases the claim
            return {"run_id": run_id, "state": "validating", "job_id": None, "candidate_id": cand["candidate_id"],
                    "validation": "in_progress", "next_command": f"{FLOW} review {run_id}"}
        _release(conn, run_id, cand["candidate_id"])  # claims of killed validations
        claim = conn.execute("INSERT INTO validations (run_id, candidate_id, passed, results, created_at, pid,"
                             " checks_sha256) VALUES (?,?,NULL,'[]',?,?,?)",
                             (run_id, cand["candidate_id"], store.now(), os.getpid(), ck)).lastrowid
    try:
        return _validated(root, conn, run, versions, plan, slots, cand, tree, guard, checks_cfg, claim)
    finally:
        with store.tx(conn):  # an unfinished claim (an error, a conflict) never blocks the next request
            _release(conn, run_id, cand["candidate_id"], claim)


def _release(conn, run_id: str, candidate_id: str, claim: int | None = None) -> None:
    """Inside tx: end validation claims (one, or all of the candidate): results stay, unfinished rows go."""
    where, args = ("id=?", (claim,)) if claim else ("run_id=? AND candidate_id=?", (run_id, candidate_id))
    conn.execute(f"DELETE FROM validations WHERE {where} AND passed IS NULL", args)
    conn.execute(f"UPDATE validations SET pid=NULL WHERE {where}", args)


def _validated(root, conn, run, versions, plan, slots, cand, tree, guard, checks_cfg, claim) -> dict:
    run_id = run["run_id"]
    # a passed validation of this candidate under this check config (a drive stopped before scheduling its
    # reviews) is reused: the checks, and any experiment they run, never run twice (ADR-0022)
    prev = conn.execute("SELECT id, results, passed, checks_sha256 FROM validations WHERE run_id=? AND candidate_id=? AND checks_sha256=?"
                        " AND passed=1 AND id<>? ORDER BY id DESC LIMIT 1",
                        (run_id, cand["candidate_id"], sha256(canonical_json(checks_cfg)), claim)).fetchone()
    if prev and (not data_unchanged(root, checks_cfg)  # the evidence was for other data: run (and refuse) again
                 or evidence_problems(root, conn, run_id, plan, cand["candidate_sha"], prev, checks_cfg)):  # damaged: made again
        prev = None
    checks = json.loads(prev["results"]) if prev else \
        _run_checks(root, run_id, cand, plan["integration"]["checks"], tree, checks_cfg, compute_approved(conn, run_id))
    passed = all(c["status"] == "passed" for c in checks)

    def record():
        if prev:  # recorded when it ran; this claim row goes when it is released
            return
        results = json.dumps(checks)
        conn.execute("UPDATE validations SET passed=?, results=?, created_at=? WHERE id=?",
                     (int(passed), results, store.now(), claim))
        store.append_event(conn, run_id, "validation_recorded",
                           {"candidate_id": cand["candidate_id"], "passed": passed, "validation_id": claim,
                            "results_sha256": sha256(results.encode("utf-8")),  # events are append-only
                            "checks": [{k: c.get(k) for k in ("check", "status", "exit_code", "reason")}
                                       for c in checks]})
    base = {"candidate_id": cand["candidate_id"], "candidate_sha": cand["candidate_sha"], "checks": checks,
            "validation_id": prev["id"] if prev else claim}  # the round's one validation from here on (_validation_of)
    if not passed:
        return _validation_failed(root, conn, run_id, versions, {**base, "reason": "checks_not_passed"}, cand, guard,
                                  record=record)
    with store.tx(conn):
        _pinned(conn, run_id, versions)
        record()

    max_rounds, max_calls = _limits(conn, run_id, plan)
    rounds_used, calls_used = _used(conn, run_id, versions[0])
    if rounds_used + 1 > max_rounds or calls_used + calls_per_round(plan) > max_calls:
        info = {**base, "reason": "review_budget_exhausted", "rounds_used": rounds_used,
                "max_review_rounds": max_rounds, "calls_used": calls_used, "max_review_calls": max_calls}
        with store.tx(conn):
            _pinned(conn, run_id, versions, cand=cand, guard=guard)
            store.apply_transition(conn, run_id, "decision_required", info)
        return {"run_id": run_id, "state": "needs_decision", "job_id": None, **info,
                "next_command": f"{FLOW} decide {run_id} --file FILE"}

    evidence = {"checks.json": checks_evidence(checks)}
    specs = []
    for s in slots:  # initial phase only; later phases start when every initial result is stored
        pk, level, role, seen = _slot_packet(conn, root, run, plan, s, "initial", cand, tree, evidence, [])
        if pk["status"] != "ready":
            return _validation_failed(root, conn, run_id, versions,
                                      {**base, "reason": "packet_blocked", "slot_id": s["slot_id"],
                                       "packet": {k: pk.get(k) for k in ("code", "missing", "secrets")}}, cand, guard)
        specs.append((s, "initial", level, role, pk["packet_id"], seen))

    with store.tx(conn):
        _pinned(conn, run_id, versions)
        if held := hold_recovery(root, conn, run_id):  # a commit during the checks: the jobs would end the recovery
            return held
        _pinned(conn, run_id, versions, cand=cand, guard=guard)
        if _used(conn, run_id, versions[0]) != (rounds_used, calls_used):  # the round and budget, now
            raise MaestroError("another review round ran meanwhile; this request is superseded, retry",
                               code="version_conflict", round=rounds_used + 1)
        inserted = _insert_jobs(conn, root, run_id, plan, versions, cand["candidate_id"], rounds_used + 1, specs)
        jobs = round_jobs(conn, run_id, versions[0], rounds_used + 1)
        store.apply_transition(conn, run_id, "validation_passed",
                               {**{k: base[k] for k in ("candidate_id", "candidate_sha", "validation_id")},
                                "round": rounds_used + 1, "jobs": [j["job_id"] for j in jobs],
                                "isolation": inserted,
                                "isolation_level": isolation_label(conn, root, run_id, versions[0])})
    for j in jobs:
        spawn(root, conn, run_id, j["job_id"])
    return _jobs_out(run_id, "reviewing", round_jobs(conn, run_id, versions[0]), existing=False,
                     candidate_sha=cand["candidate_sha"], checks=checks)


def _jobs_out(run_id, state, jobs, existing, **extra) -> dict:
    first = jobs[0]["job_id"]
    return {"run_id": run_id, "state": state, "job_id": first, "round": jobs[0]["round"],
            "candidate_id": jobs[0]["candidate_id"], "jobs": [job_view(j) for j in jobs],
            "existing": existing, **extra,
            "next_command": f"{FLOW} review {run_id} --wait --job {first}"}


# --- long poll ----------------------------------------------------------------------------------

def wait(root: Path, conn, run_id: str, job_id: str, seconds: float | None = None) -> dict:
    """`flow review ID --wait --job JOB`. Reads only: never creates jobs or rounds."""
    seconds = wait_seconds(root) if seconds is None else seconds
    job(conn, run_id, job_id)
    with store.tx(conn):
        conn.execute("UPDATE review_jobs SET poll_count=poll_count+1 WHERE job_id=?", (job_id,))
        n = conn.execute("SELECT poll_count FROM review_jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        store.append_event(conn, run_id, "review_polled", {"job_id": job_id, "poll": n})
    deadline = time.monotonic() + seconds
    while True:
        reconcile(conn, run_id)
        j = job(conn, run_id, job_id)
        left = deadline - time.monotonic()
        if j["state"] not in ("queued", "running") or left <= 0:
            break
        time.sleep(min(0.1, left))  # ponytail: SQLite polling; a notify pipe if latency matters
    if j["state"] == "done":
        return {"job_id": job_id, "state": "done", "result_ref": j["result_ref"],
                "next_command": f"{FLOW} respond {run_id} --file FILE"}
    if j["state"] in ("failed", "interrupted"):
        raise MaestroError(f"review job {job_id} {j['state']}: {j['failure'] or 'worker gone'}",
                           code=f"review_job_{j['state']}", job_id=job_id, state=j["state"],
                           failure=j["failure"], failure_detail=j["failure_detail"],
                           next_command=next_command(conn, run_id))
    # A short long-poll (e.g. a lead with a short shell limit) that keeps returning "running":
    # propose an escalating extra wait instead of tight polling.
    short = seconds < DEFAULT_WAIT
    n_short = j["short_polls"] + 1 if short else 0
    with store.tx(conn):
        conn.execute("UPDATE review_jobs SET short_polls=? WHERE job_id=?", (n_short, job_id))
    retry = RETRY_AFTER[min(n_short - 1, len(RETRY_AFTER) - 1)] if short else 0  # 0, 30, 60, 120, 120...
    return {"job_id": job_id, "state": "running", "elapsed": int(time.time() - j["created_ts"]),
            "retry_after": retry}


# --- respond ------------------------------------------------------------------------------------

def _findings(conn, root: Path, j) -> list[dict]:
    return _result(conn, root, j)["findings"]


ACTION_SEVERITIES = ("blocking", "major")
# one argv element: Linux caps it at 128 KiB (MAX_ARG_STRLEN); macOS caps the whole argv+env near 1 MiB
ARGV_PROMPT_MAX = 128 * 1024 - 1 if sys.platform.startswith("linux") else 768 * 1024  # a minor finding is reported but does not force a fix round


def _open(conn, root: Path, j) -> list[tuple[dict, bool]]:
    """(finding, judged by a later phase) for the findings of job `j` that still need action: blocking or
    major, and not retracted. A later phase of the round (reveal of the same slot, reconciliation of any
    slot) judges earlier records; the latest phase that judged a finding decides, and it is retracted only
    if every verdict of that phase says so."""
    from .review_routing import _ref
    rank = PHASES.index(j["phase"])
    by_phase: dict = {}  # ref -> {phase rank: [verdicts]}
    for x in conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND plan_version=? AND round=? AND state='done'",
                          (j["run_id"], j["plan_version"], j["round"])).fetchall():
        if PHASES.index(x["phase"]) > rank:
            for v in _result(conn, root, x).get("verdicts", []):
                by_phase.setdefault(v["ref"], {}).setdefault(PHASES.index(x["phase"]), []).append(v["verdict"])

    out = []
    for f in _findings(conn, root, j):
        phases = by_phase.get(_ref(j, f["id"]))
        if f["severity"] in ACTION_SEVERITIES and not (phases and all(v == "retracted" for v in phases[max(phases)])):
            out.append((f, bool(phases)))
    return out


def _open_findings(conn, root: Path, j) -> list[dict]:
    """The open defects of job `j`: the author answers each one and the lead fixes it. A record without a
    `kind` (written before ADR-0027) is a defect."""
    return [f for f, _ in _open(conn, root, j) if f.get("kind") != review_routing.MISSING_EVIDENCE]


def _open_gaps(conn, root: Path, j) -> list[dict]:
    """The open `missing_evidence` findings of job `j` (ADR-0027): review material is missing, so a person
    has it recovered or dismisses them; never the lead's to fix. A blind (L0) reviewer was denied the
    evidence on purpose: its gap counts only once a later phase, which has the evidence, upheld it."""
    dismissed = _dismissed(conn, j["job_id"])
    return [f for f, judged in _open(conn, root, j) if f.get("kind") == review_routing.MISSING_EVIDENCE
            and (judged or j["level"] != "L0") and f["id"] not in dismissed]


def _round_final(conn, root: Path, run_id: str, j) -> bool:
    """Every planned phase of `j`'s round that comes after `j`'s own phase has a stored result (whatever
    the run's state: an interrupted or parked review is not final either). With no later phase planned,
    or for a job of an earlier round or plan: final."""
    run = store.get_run(conn, run_id)
    cur = round_jobs(conn, run_id, run["plan_version"])
    if j["plan_version"] != run["plan_version"] or not cur or j["round"] != cur[0]["round"]:
        return True
    later = {(sl["slot_id"], ph) for sl in review_routing.required_slots(plan_of(conn, root, run))
             for ph in sl["phases"] if PHASES.index(ph) > PHASES.index(j["phase"])}  # only these can judge j
    return later <= {(x["review_slot_id"], x["phase"]) for x in cur if x["state"] == "done"}


def respond(root: Path, conn, run_id: str, doc) -> dict:
    """`flow respond ID --file FILE`: {job_id, scope_id, candidate_id, responses: [...]}."""
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) for k in ("job_id", "scope_id", "candidate_id")) \
            or not isinstance(doc.get("responses"), list):
        raise MaestroError("response needs job_id, scope_id, candidate_id (strings) and responses (list)",
                           code="invalid_response")
    j = job(conn, run_id, doc["job_id"])
    if j["state"] != "done":
        raise MaestroError(f"review job {j['job_id']} has no stored result (state {j['state']})",
                           code="results_not_ready", state=j["state"],
                           next_command=f"{FLOW} review {run_id} --wait --job {j['job_id']}")
    if not _round_final(conn, root, run_id, j):
        # a later phase may still retract or reopen a finding: which answers are required is not final yet
        raise MaestroError("the round's review phases have not all finished; answer when they have",
                           code="results_not_ready", state=store.get_run(conn, run_id)["state"],
                           next_command=next_command(conn, run_id))
    if (doc["scope_id"], doc["candidate_id"]) != (j["scope_id"], j["candidate_id"]):
        raise MaestroError("scope_id/candidate_id do not match the review job", code="response_mismatch",
                           expected={"scope_id": j["scope_id"], "candidate_id": j["candidate_id"]})
    ids = [f["id"] for f in _findings(conn, root, j)]  # any finding may be answered; open ones must be
    required = [f["id"] for f in _open_findings(conn, root, j)]
    seen = []
    for r in doc["responses"]:
        if not isinstance(r, dict) or r.get("finding_id") not in ids or r.get("status") not in STATUSES:
            raise MaestroError(f"bad response entry {r!r}: finding_id must be one of {ids}, status one of "
                               f"{list(STATUSES)}", code="invalid_response")
        if r["finding_id"] in seen:
            raise MaestroError(f"two responses for {r['finding_id']}", code="invalid_response")
        seen.append(r["finding_id"])
    if missing := [i for i in required if i not in seen]:
        raise MaestroError(f"required responses missing for {missing}", code="missing_responses", missing=missing)
    run = store.get_run(conn, run_id)
    job_plan = _frozen_json(conn, root, run_id, f"plan-v{j['plan_version']}.json")
    author = next(t["owner"] for t in job_plan["tasks"] if t["task_id"] == j["scope_id"])
    latest = latest_candidate(conn, run_id, j["plan_version"], review_task(job_plan))
    cur = round_jobs(conn, run_id, run["plan_version"])
    stale = (j["plan_version"] != run["plan_version"] or latest is None
             or latest["candidate_id"] != j["candidate_id"] or not cur or j["round"] != cur[0]["round"])
    data = canonical_json(doc)
    with evaluating(root, conn, run_id):
        prior = conn.execute("SELECT * FROM responses WHERE job_id=? AND author=?", (j["job_id"], author)).fetchone()
        if prior is not None:
            if prior["doc_sha256"] != sha256(data):
                raise MaestroError(f"a different response for {j['job_id']} by {author} is already recorded",
                                   code="response_conflict")
            return {"run_id": run_id, "job_id": j["job_id"], "state": store.get_run(conn, run_id)["state"],
                    "stale": bool(prior["stale"]), "idempotent": True}
        conn.execute("INSERT INTO responses VALUES (?,?,?,?,?,?,?,?)",
                     (j["job_id"], author, run_id, j["candidate_id"], int(stale), data.decode(), sha256(data),
                      store.now()))
        store.append_event(conn, run_id, "response_recorded",
                           {"job_id": j["job_id"], "author": author, "stale": stale,
                            "statuses": {s: sum(r["status"] == s for r in doc["responses"]) for s in STATUSES}})
        if not stale:
            _evaluate(conn, root, run_id)
        state = store.get_run(conn, run_id)["state"]
    out = {"run_id": run_id, "job_id": j["job_id"], "state": state, "stale": stale, "idempotent": False}
    if stale:
        out["note"] = "response is for an old candidate/round/plan: kept in history only"
    out["next_command"] = next_command(conn, run_id)
    return out


def _evaluate(conn, root: Path, run_id: str, decided: bool = False) -> None:
    """Inside tx: move a responding run once every required response of the current round is in."""
    run = store.get_run(conn, run_id)
    if run["state"] != "responding":
        return
    plan = plan_of(conn, root, run)
    jobs = round_jobs(conn, run_id, run["plan_version"])
    resp = {r["job_id"]: json.loads(r["doc"]) for r in conn.execute(
        "SELECT * FROM responses WHERE run_id=? AND stale=0", (run_id,))}
    planned = {(sl["slot_id"], ph) for sl in review_routing.required_slots(plan) for ph in sl["phases"]}
    have = {(j["review_slot_id"], j["phase"]) for j in jobs if j["state"] == "done"}
    if not jobs or not planned <= have or any(j["job_id"] not in resp for j in jobs):
        return  # a required result or response is missing
    still = {j["job_id"]: [f for f in _open_findings(conn, root, j) if f["id"] not in _dismissed(conn, j["job_id"])]
             for j in jobs}  # what a person dismissed stays dismissed, whatever the run parks for next
    open_ids = {i: {f["id"] for f in fs} for i, fs in still.items()}
    if any(i not in {r["finding_id"] for r in resp[j["job_id"]]["responses"]} for j in jobs for i in open_ids[j["job_id"]]):
        return  # an open finding without an answer (answered before its verdicts were final): never done
    statuses = [r["status"] for j in jobs for r in resp[j["job_id"]]["responses"]
                if r["finding_id"] in open_ids[j["job_id"]]]  # answers to minor or retracted ones change nothing
    max_rounds, _ = _limits(conn, run_id, plan)
    round_ = jobs[0]["round"]
    info = {"round": round_, "statuses": statuses}
    latest = latest_candidate(conn, run_id, run["plan_version"], review_task(plan))
    from . import integration, questions  # late: they import this module
    val = _validation_of(conn, run_id, latest["candidate_id"])
    stale = integration.current_problems(root, conn, run, plan, latest) if plan["mode"] == "parallel" \
        else _lead_problems(root, run, plan, latest, val)
    if plan["mode"] == "parallel" and val and val["checks_sha256"] != (ck := integration.checks_sha(root, plan)):
        stale.append({"reason": "checks_changed", "validated_under": val["checks_sha256"], "current": ck})
    ruling = finding_ruling(conn, run_id) if decided else None  # a person's answer to a needs_user park
    if ruling == "dismiss":
        statuses = [x for x in statuses if x != "needs_user"]
        _record_dismissed(conn, run_id, jobs, resp, open_ids)
    elif ruling == "uphold":
        statuses = ["accepted" if x == "needs_user" else x for x in statuses]
    if ruling:
        info = {**info, "ruling": ruling}
    gaps = {j["job_id"]: _open_gaps(conn, root, j) for j in jobs}
    parked = _park_reason(conn, run_id) if decided else None
    problems = [] if statuses else evidence_problems(root, conn, run_id, plan, latest["candidate_sha"], val)
    moved = _moved(root, conn, run, plan, latest) if not statuses and (
        problems or any(gaps.values()) or parked == EVIDENCE) else []
    if parked == EVIDENCE and ruling == "dismiss" and not moved:  # a person: the evidence is enough as it is
        _dismiss(conn, run_id, [{"job_id": i, "finding_id": f["id"]} for i, fs in gaps.items() for f in fs])
        gaps = {}
    if not statuses and (problems or moved or any(gaps.values())):
        # nothing to fix, but nothing shows it works either. The person decides about this candidate: once a
        # worktree holds another one, no answer goes on by itself (hold_recovery checks it again later)
        info = {**info, "evidence": problems, "moved": moved, "max_review_rounds": max_rounds,
                "candidate_id": latest["candidate_id"], "candidate_sha": latest["candidate_sha"],
                "findings": [_finding_view(j, f) for j in jobs for f in gaps.get(j["job_id"], [])]}
        if moved or ruling == "dismiss" or parked not in (EVIDENCE, "review_budget_exhausted"):
            store.apply_transition(conn, run_id, "decision_required", {**info, "reason": EVIDENCE})
            return
        # a person had it recovered: the same candidate is validated (damaged evidence is made again) and
        # reviewed once more, within the review budget; no lead call is owed
        statuses, info = ["evidence_recovery"], {**info, "reason": "evidence_recovery"}
    elif stale and not statuses:  # the reviewed candidate is no longer what the worktrees/checks hold
        statuses, info = ["inputs_changed"], {**info, "reason": "inputs_changed", "problems": stale}
    if statuses:  # what a person deciding on this park needs to see
        info = {"findings": [_finding_view(j, f) for j in jobs for f in still[j["job_id"]]], **info}
    if "needs_user" in statuses and not decided:
        store.apply_transition(conn, run_id, "decision_required", {**info, "reason": "needs_user"})
    elif statuses:
        if round_ < max_rounds:
            store.apply_transition(conn, run_id, "rework_required", info)
        else:
            store.apply_transition(conn, run_id, "decision_required", {**info, "reason": "review_budget_exhausted"})
    else:
        from . import specialists  # late: it imports this module
        if all(j["candidate_id"] == latest["candidate_id"] for j in jobs) and val and val["passed"] \
                and not questions.open_blockers(conn, run_id) \
                and not specialists.required_pending(root, conn, run):  # every open question and required document
            if fixed := _fixes_verified(conn, run_id, run["plan_version"], latest, round_):
                store.append_event(conn, run_id, "findings_fix_verified",
                                   {"candidate_id": latest["candidate_id"], "candidate_sha": latest["candidate_sha"],
                                    "round": round_, "findings": fixed})
            store.apply_transition(conn, run_id, "completion_verified",
                                   {**info, "candidate_id": latest["candidate_id"],
                                    "candidate_sha": latest["candidate_sha"], "validation_id": val["id"]})


EVIDENCE = "evidence_incomplete"  # the park of a run whose execution evidence is missing or damaged (ADR-0027)


def _finding_view(j, f: dict) -> dict:
    return {"scope_id": j["scope_id"], "job_id": j["job_id"], "kind": f.get("kind", "defect"),
            **{k: f[k] for k in ("id", "severity", "location", "observed")}}


def _park_reason(conn, run_id: str) -> str | None:
    row = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='decision_required' ORDER BY seq DESC LIMIT 1",
                       (run_id,)).fetchone()
    return row and json.loads(row[0]).get("reason")


def _moved(root: Path, conn, run, plan: dict, latest) -> list[dict]:
    """How the worktrees no longer hold the reviewed candidate `latest` ([]: they do)."""
    if plan["mode"] == "parallel":
        from . import integration  # late: integration imports this module
        return integration.moved(root, conn, run, latest)
    return [p for p in _lead_problems(root, run, plan, latest, None) if p["reason"] != "checks_changed"]


def _recovery_pin(conn, run_id: str) -> dict | None:
    """The approved evidence recovery the run is in (its rework_required payload, which names the candidate),
    or None: over once its review round started, the plan changed, or the runtime itself has a reason for
    another candidate (a lead's commit, or a check that ran and failed)."""
    for e in conn.execute("SELECT type, payload FROM events WHERE run_id=? AND type IN ('rework_required',"
                          " 'validation_passed','spec_or_plan_changed','lead_committed','validation_failed','task_ready')"
                          " ORDER BY seq DESC", (run_id,)):
        p = json.loads(e["payload"])
        if e["type"] == "task_ready" and not _fixable(p.get("missing_evidence") or []):
            continue
        if e["type"] == "validation_failed" and not (p.get("reason") == "checks_not_passed" and _fixable(p["checks"])):
            continue  # a check could not run, or a packet was blocked: still the same recovery
        return p if e["type"] == "rework_required" and p.get("reason") == "evidence_recovery" else None
    return None


def hold_recovery(root: Path, conn, run_id: str, frozen: dict | None = None) -> dict | None:
    """An approved evidence recovery validates and reviews one candidate (ADR-0027). If a worktree holds
    another one, or `frozen` (a candidate just frozen: the reviewed one, or in mode C a task's input of it) is
    another one, the run is parked again and nothing goes on by itself. Compared with the approved candidate,
    never the latest one. Inside a transaction it parks in that transaction. Returns the parked result, or
    None to go on."""
    run, pin = store.get_run(conn, run_id), _recovery_pin(conn, run_id)
    if pin is None or run["state"] not in ("implementing", "validating"):
        return None
    from . import integration  # late: integration imports this module
    plan = plan_of(conn, root, run)
    moved = _moved(root, conn, run, plan, pin)
    if frozen is not None and not moved:
        want = pin if frozen["task_id"] == review_task(plan) else \
            integration.inputs_of(root, conn, run, pin)[frozen["task_id"]]
        if frozen["candidate_id"] != want["candidate_id"]:
            moved = [{"task_id": frozen["task_id"], "reason": "candidate_changed",
                      "reviewed_sha": want["candidate_sha"], "head": frozen["candidate_sha"]}]
    if not moved:
        return None
    info = {"reason": EVIDENCE, **{k: pin[k] for k in ("candidate_id", "candidate_sha", "round")}, "moved": moved,
            "evidence": [], "findings": [], "max_review_rounds": _limits(conn, run_id, plan)[0]}
    with nullcontext() if conn.in_transaction else store.tx(conn):
        _pinned(conn, run_id, (run["plan_version"], run["brief_version"]), ("implementing", "validating"))
        store.apply_transition(conn, run_id, "decision_required", info)
    return {"run_id": run_id, "state": "needs_decision", "job_id": None, **info,
            "next_command": next_command(conn, run_id)}


def refuse_other_candidate(root: Path, conn, run_id: str, frozen: dict | None = None) -> None:
    """hold_recovery for `flow ready`: the run is parked and the command refused."""
    refuse_held(hold_recovery(root, conn, run_id, frozen))


def refuse_held(held: dict | None) -> None:
    """Raise for a parked result of hold_recovery, after the transaction that parked the run."""
    if held:
        raise MaestroError("the approved evidence recovery is for another candidate than the worktrees hold",
                           code=EVIDENCE, moved=held["moved"], next_command=held["next_command"])


def finding_ruling(conn, run_id: str) -> str | None:
    """"uphold" | "dismiss" if a person answered the question linked to the run's latest park with an
    option that rules on its findings (needs_user), else None."""
    park = conn.execute("SELECT seq FROM events WHERE run_id=? AND type='decision_required' ORDER BY seq DESC LIMIT 1",
                        (run_id,)).fetchone()
    if park is None:
        return None
    for q in conn.execute("SELECT q.options, d.choice FROM questions q JOIN question_decisions d USING (run_id, question_id)"
                          " WHERE q.run_id=? AND q.park_seq=? AND d.resolution_source='human'", (run_id, park[0])):
        opt = next((o for o in json.loads(q["options"]) if o["id"] == q["choice"]), None) or {}
        if (opt.get("effect") or {}).get("findings") in ("uphold", "dismiss"):
            return opt["effect"]["findings"]
    return None


def _fixes_verified(conn, run_id: str, plan_version: int, latest, round_: int) -> list[dict]:
    """Inside the completing tx: findings of earlier rounds that the author accepted or said were fixed
    and that the completing candidate resolves: it is a different (later) candidate, it passed the checks,
    and its own review round left nothing open. Recorded once, at completion; never before."""
    out = []
    for r in conn.execute("SELECT r.job_id, r.doc, j.candidate_id, j.round, j.scope_id, j.review_slot_id, j.phase"
                          " FROM responses r JOIN review_jobs j USING (job_id) WHERE r.run_id=? AND j.plan_version=?"
                          " AND j.round<? ORDER BY j.round, j.job_id", (run_id, plan_version, round_)):
        if r["candidate_id"] == latest["candidate_id"]:
            continue
        for x in json.loads(r["doc"])["responses"]:
            if x["status"] in ("accepted", "fixed"):
                out.append({"job_id": r["job_id"], "finding_id": x["finding_id"], "round": r["round"],
                            "scope_id": r["scope_id"], "slot_id": r["review_slot_id"], "phase": r["phase"],
                            "reviewed_candidate_id": r["candidate_id"], "response": x["status"]})
    return out


def _lead_problems(root: Path, run, plan, latest, val) -> list[dict]:
    """A/B: why the reviewed candidate is no longer what completes ([] if it is): validated under
    the current checks config; the lead branch tip and worktree HEAD are exactly it, clean."""
    from . import integration  # late: integration imports this module
    problems, ck = [], integration.checks_sha(root, plan)
    if val is None or val["checks_sha256"] != ck:
        problems.append({"reason": "checks_changed", "validated_under": val and val["checks_sha256"], "current": ck})
    tid = lead_task(plan)["task_id"]
    state = integration._wt_state(integration._wt(root, run["run_id"], tid))
    tip = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q",
                          f"refs/heads/maestro/{run['run_id']}/{tid}^{{commit}}"], capture_output=True, text=True)
    if state is None:
        problems.append({"task_id": tid, "reason": "worktree_missing"})
    elif tip.stdout.strip() != latest["candidate_sha"] or state[0] != latest["candidate_sha"] or state[1]:
        problems.append({"task_id": tid, "reason": "lead_changed", "reviewed_sha": latest["candidate_sha"],
                         "branch_tip": tip.stdout.strip() or None, "head": state[0],
                         "uncommitted": sorted({c["path"] for c in state[1]})})
    return problems


# --- decisions (run scope) and resume -----------------------------------------------------------

def _bind_fallback(conn, root: Path, run, a: dict) -> dict:
    """Inside tx: an approval names a fallback entry of the run's current routing and is bound to
    the concrete model that entry resolves to now (spec 2.3)."""
    if run["plan_version"] is None:
        raise MaestroError("approve_fallbacks needs a submitted plan", code="invalid_decision")
    roles = _frozen_json(conn, root, run["run_id"], f"routing-v{run['plan_version']}.json")["roles"]
    fb = next((f for f in (roles.get(a["role"]) or {}).get("fallback") or []
               if (f["model_ref"], f["effort"]) == (a["model_ref"], a["effort"])), None)
    if fb is None:
        raise MaestroError(f"{a['role']} has no fallback {a['model_ref']}/{a['effort']} in plan v{run['plan_version']}",
                           code="invalid_decision")
    return {**a, "plan_version": run["plan_version"], "target": mr.target(fb)}


def _rebind(conn, root: Path, run, rel: str, question, approve: list) -> None:
    """Inside tx: a repeated approval binds to the concrete model its fallback resolves to now
    (recorded as a new event when that changed since the last binding)."""
    if not approve:
        return
    bound, skipped = [], []
    for a in approve:  # each fallback on its own: one that left the plan skips only its own entry
        try:
            bound.append(_bind_fallback(conn, root, run, a))
        except MaestroError as e:
            skipped.append({**a, "reason": str(e)})
    ident = lambda xs: [(x["role"], x["model_ref"], x["effort"], x.get("target")) for x in xs]
    last = [json.loads(p) for (p,) in conn.execute(
        "SELECT payload FROM events WHERE run_id=? AND type='run_decision_recorded' ORDER BY seq", (run["run_id"],))]
    last = next((d for d in reversed(last) if d.get("path") == rel), {})
    if ident(bound) != ident(last.get("approve_fallbacks") or []) or ident(skipped) != ident(last.get("skipped") or []):
        store.append_event(conn, run["run_id"], "run_decision_recorded",
                           {"path": rel, "sha256": store.artifact_sha(conn, run["run_id"], rel), "question": question,
                            "extra_review_rounds": 0, "extra_real_calls": 0, "approve_fallbacks": bound,
                            "skipped": skipped, "rebound": True})


def decide_run(root: Path, conn, run_id: str, doc, question: str | None = None) -> dict:
    """Run-scope decision: {"decision": str, "extra_review_rounds"?: int, "extra_real_calls"?: int,
    "approve_fallbacks"?: [{role, model_ref, effort}]}.
    Resolves needs_decision."""
    if not isinstance(doc, dict) or not isinstance(doc.get("decision"), str) or not doc["decision"].strip():
        raise MaestroError("decision file needs a non-empty 'decision' string", code="invalid_decision")
    for key in ("extra_review_rounds", "extra_real_calls"):
        v = doc.get(key, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise MaestroError(f"{key} must be a non-negative integer", code="invalid_decision")
    approve = doc.get("approve_fallbacks", [])  # spec 2.3: a fallback needs a recorded, specific approval
    if not isinstance(approve, list) or not all(
            isinstance(a, dict) and set(a) == {"role", "model_ref", "effort"} and all(isinstance(v, str) for v in a.values())
            for a in approve):
        raise MaestroError("approve_fallbacks must list {role, model_ref, effort} objects", code="invalid_decision")
    extra = doc.get("extra_review_rounds", 0)
    data = pretty_json({"schema_version": 1, "question": question, **doc})
    rel = f"decisions/run-{sha256(data)[:16]}.json"
    with evaluating(root, conn, run_id):
        run = store.get_run(conn, run_id)
        if store.artifact_sha(conn, run_id, rel):  # a retry; an approval re-binds if its model was remapped
            _rebind(conn, root, run, rel, question, approve)
            return {"run_id": run_id, "state": run["state"], "path": rel, "idempotent": True}
        approve = [_bind_fallback(conn, root, run, a) for a in approve]
        superseded = []
        digest, _ = write_once(_run_dir(root, run_id) / rel, data)
        store.record_artifact(conn, run_id, rel, digest)
        store.append_event(conn, run_id, "run_decision_recorded",
                           {"path": rel, "sha256": digest, "question": question, "extra_review_rounds": extra,
                            "extra_real_calls": doc.get("extra_real_calls", 0), "approve_fallbacks": approve})
        from . import autopilot  # late: the follow-up is owed in the same transaction as the decision
        autopilot.schedule(conn, run_id, rel, "run decision recorded")
        if run["state"] == "needs_decision":
            from . import questions  # late: questions imports this module
            superseded = questions.supersede_checkpoint(conn, run_id, question)  # answered by this file
            store.apply_transition(conn, run_id, "decision_resolved", {"path": rel})
            _evaluate(conn, root, run_id, decided=True)
        state = store.get_run(conn, run_id)["state"]
    if superseded:  # resumes that waited only on that question go now, once (ADR-0007)
        from . import questions
        questions.consume_resumes(root, conn, run_id)
        state = store.get_run(conn, run_id)["state"]
    return {"run_id": run_id, "state": state, "path": rel, "idempotent": False,
            "next_command": next_command(conn, run_id)}


def resume(root: Path, conn, run_id: str, restart: bool = False, check: bool = False) -> dict:
    """`flow resume ID [--restart | --check]`: recover interrupted/failed jobs of the current round.
    Selection and requeue happen under one write lock, and each requeue is conditional on the job
    row as observed, so concurrent resumes restart a job exactly once."""
    from . import questions  # late: questions imports this module
    reconcile(conn, run_id)
    resumed_tasks = questions.consume_resumes(root, conn, run_id)  # answers committed before a restart
    run = store.get_run(conn, run_id)
    if run["state"] == "reviewing":  # a worker that died between a phase's last result and the next phase
        cur = round_jobs(conn, run_id, run["plan_version"])
        if cur:
            with evaluating(root, conn, run_id):
                _maybe_stored(conn, root, run_id, cur[0])
            advance(root, conn, run_id, run["plan_version"], cur[0]["round"])
    requeued = []
    if restart:  # packets a killed worker left, of every finished job (done and superseded ones too);
        _sweep_packets(conn, run_id, live=("queued", "running", "interrupted"))  # interrupted: once its CLI is gone
    with evaluating(root, conn, run_id):
        run = store.get_run(conn, run_id)
        jobs = round_jobs(conn, run_id, run["plan_version"]) if run["plan_version"] else []
        stuck = [j for j in jobs if j["state"] in ("interrupted", "failed")]
        out = {"run_id": run_id, "state": run["state"], "jobs": [job_view(j) for j in stuck],
               "resumed_tasks": resumed_tasks}
        if run["state"] not in ("interrupted", "reviewing") or not stuck:
            return {**out, "resumed": [], "next_command": next_command(conn, run_id)}
        if not (restart or check):
            return {**out, "resumed": [], "choices": ["--restart", "--check"],
                    "next_command": f"{FLOW} resume {run_id} --restart"}
        if check:  # result confirmation: only a stored, recorded result counts
            found = [j["job_id"] for j in stuck
                     if j["result_ref"] and store.artifact_sha(conn, run_id, j["result_ref"])]
            for job_id in found:
                conn.execute("UPDATE review_jobs SET state='done', updated_at=? WHERE job_id=?", (store.now(), job_id))
            if len(found) == len(stuck) and run["state"] == "interrupted":
                store.apply_transition(conn, run_id, "resume_selected", {"choice": "check", "jobs": found})
                _maybe_stored(conn, root, run_id, stuck[0])
            missing = [j["job_id"] for j in stuck if j["job_id"] not in found]
        else:
            _check_roles(conn, root, run, sorted({j["role"] for j in stuck}))  # under the pinned mode
            for j in stuck:  # a CLI left running by a killed worker never overlaps the rerun
                _settle_attempts(conn, root, j)
            _sweep_packets(conn, run_id)  # the stuck jobs' too, now that their CLIs are gone
            for j in stuck:
                cur = conn.execute("UPDATE review_jobs SET state='queued', pid=NULL, failure=NULL, failure_detail=NULL,"
                                   " created_ts=?, updated_at=? WHERE job_id=? AND state=? AND attempts=? AND pid IS ?",
                                   (time.time(), store.now(), j["job_id"], j["state"], j["attempts"], j["pid"]))
                if cur.rowcount:
                    requeued.append(j["job_id"])
            if requeued and run["state"] == "interrupted":
                store.apply_transition(conn, run_id, "resume_selected", {"choice": "restart", "jobs": requeued})
    if check:
        advance(root, conn, run_id, run["plan_version"], stuck[0]["round"])  # the next phase, if due
        return {**out, "state": store.get_run(conn, run_id)["state"], "resumed": found, "no_result": missing,
                "next_command": f"{FLOW} resume {run_id} --restart" if missing else next_command(conn, run_id)}
    for job_id in requeued:
        spawn(root, conn, run_id, job_id)
    return {**out, "state": "reviewing", "resumed": requeued,
            "next_command": f"{FLOW} review {run_id} --wait --job {stuck[0]['job_id']}"}


LAUNCH_GRACE_S = 120  # how long a spawned attempt may take to record its process group


def _settle_attempts(conn, root: Path, j) -> None:
    """Inside tx (restart): every unfinished real attempt of the job must be provably gone. A
    recorded group is killed (its leader start time verified); an attempt without a record may
    still be starting, so it is unknown (no rerun) until LAUNCH_GRACE_S passed since it began."""
    attempts = _job_dir(root, j) / "attempts"
    rows = conn.execute("SELECT id, attempt_id, created_at FROM invocations WHERE job_id=? AND ok IS NULL"
                        " AND adapter!=?", (j["job_id"], FakeAdapter.name)).fetchall()
    from .adapters import interactive  # late: it imports this module
    for r in rows:
        if interactive.is_interactive_attempt(attempts / r["attempt_id"]):  # an app in a pane, not a process group
            interactive.settle(root, attempts / r["attempt_id"])
            continue
        age = time.time() - datetime.fromisoformat(r["created_at"]).timestamp()
        if adapter_base.record_state(attempts / r["attempt_id"] / adapter_base.PGID_FILE) == "missing" \
                and age < LAUNCH_GRACE_S:
            raise MaestroError(f"attempt {r['attempt_id']} of {j['job_id']} may still be starting (no process "
                               f"group record yet); retry in {int(LAUNCH_GRACE_S - age) + 1}s",
                               code="attempt_state_unknown", job_id=j["job_id"], attempt_id=r["attempt_id"])
    kill_attempt_groups(attempts)
    for r in rows:
        conn.execute("UPDATE invocations SET ok=0, result=? WHERE id=?",
                     (json.dumps({"failure": "abandoned", "failure_detail": "worker gone; settled on restart"}),
                      r["id"]))


def next_command(conn, run_id: str) -> str | None:
    run = store.get_run(conn, run_id)
    s = run["state"]
    jobs = round_jobs(conn, run_id, run["plan_version"]) if run["plan_version"] else []
    if s == "specified":
        return f"{FLOW} context {run_id} --task TASK"
    if s in ("implementing", "validating"):
        from . import integration  # late
        return integration.next_command(conn, run_id) or f"{FLOW} review {run_id}"
    if s == "reviewing":
        pending = [j for j in jobs if j["state"] != "done"]
        if any(j["state"] in ("failed", "interrupted") for j in pending):
            return f"{FLOW} resume {run_id} --restart"
        if not pending:  # every job done, the next phase not started (its worker stopped): resume starts it
            return f"{FLOW} resume {run_id}"
        return f"{FLOW} review {run_id} --wait --job {(pending or jobs)[0]['job_id']}"
    if s == "responding":
        return f"{FLOW} respond {run_id} --file FILE"
    if s == "needs_decision":
        q = conn.execute("SELECT question_id FROM questions WHERE run_id=? AND state IN ('open','held') ORDER BY n"
                         " LIMIT 1", (run_id,)).fetchone()
        return f"{FLOW} decide {run_id} --question {q[0]} --file FILE" if q else f"{FLOW} decide {run_id} --file FILE"
    if s == "interrupted":
        return f"{FLOW} resume {run_id} --restart"
    return None


# --- the headless lead (demo / fake) ------------------------------------------------------------

def start_task(root: Path, conn, run_id: str, task_id: str) -> dict:
    """`flow context ID --task TASK`: the lead's worktree and packet. specified -> implementing."""
    run = store.get_run(conn, run_id)
    plan = plan_of(conn, root, run)
    task = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
    if task is None:
        raise MaestroError(f"task {task_id!r} is not in the plan", code="unknown_task")
    role, level = f"{task['owner']}_lead", plan["context_defaults"].get("lead", "L2")
    wt = workspace.create_worktree(root, run_id, task_id, run["base_sha"])
    mem = _memory(conn, root, run, role=role, level=level, destination=task["owner"], task_id=task_id,
                  job_id=f"lead-{task_id}", query=task["deliverable"])
    pk = packets.build_packet(conn, root, run_id, task_id=task_id, role=role, level=level,
                              destination=task["owner"], memory=mem)
    if pk["status"] != "ready":
        raise MaestroError(f"lead packet blocked: {pk['code']}", code="packet_blocked",
                           **{k: pk.get(k) for k in ("missing", "secrets")})
    dest = _run_dir(root, run_id) / "lead" / task_id / pk["packet_id"] / "packet"
    if not dest.exists():
        packets.materialize(pk, dest)
    with store.tx(conn):
        if store.get_run(conn, run_id)["state"] == "specified":
            store.apply_transition(conn, run_id, "lead_packet_received",
                                   {"task_id": task_id, "role": role, "packet_id": pk["packet_id"], "level": level})
        state = store.get_run(conn, run_id)["state"]
    return {"run_id": run_id, "state": state, "task_id": task_id, "role": role, "level": level,
            "packet_id": pk["packet_id"], "packet_dir": str(dest), "worktree": wt["path"],
            "branch": wt["branch"], "next_command": f"{FLOW} review {run_id}"}


def _fixable(checks: list[dict]) -> bool:
    """A failed validation the lead can fix: a registered check ran and failed, and nothing else went
    wrong (no check that could not run, no modified tree)."""
    return any(c.get("check") and c.get("status") == "failed" for c in checks) \
        and not any(c.get("status") == "not_run" or not c.get("check") for c in checks)


def _validations_in_plan(conn, run, task_id: str) -> list[dict]:
    """validation_recorded payloads of this task's candidates since the current plan was submitted, in
    order (a candidate id has no plan version: the same commit may be validated under several plans)."""
    from .metrics import _plan_window  # late: metrics imports this module
    events = conn.execute("SELECT seq, type, payload FROM events WHERE run_id=? ORDER BY seq",
                          (run["run_id"],)).fetchall()
    start, end = _plan_window(events, run["plan_version"])
    mine = {r[0] for r in conn.execute("SELECT candidate_id FROM candidates WHERE run_id=? AND plan_version=?"
                                       " AND task_id=?", (run["run_id"], run["plan_version"], task_id))}
    return [p for e in events if start < e["seq"] < end and e["type"] == "validation_recorded"
            for p in [json.loads(e["payload"])] if p.get("candidate_id") in mine]


def _failed_checks(conn, root: Path, run, task_id: str) -> list[dict]:
    """Fixable failed validations of this task under the current plan: each one owes the lead a fix
    call. Single-lead modes only (mode C validates through its ready records)."""
    if not run["plan_version"] or plan_of(conn, root, run)["mode"] not in SINGLE_LEAD_MODES:
        return []
    return [v for v in _validations_in_plan(conn, run, task_id) if not v["passed"] and _fixable(v["checks"])]


def checks_fixes_owed(conn, root: Path, run, task_id: str) -> int | None:
    """The number of fixable failed validations of this task if the LATEST validation of its latest
    candidate is one of them (so the next lead call fixes it), else None."""
    if not run["plan_version"]:
        return None
    if plan_of(conn, root, run)["mode"] == "parallel":  # its own failed ready checks or an assigned integration
        return (len(_ready_fails(conn, run, task_id)) + len(fix_assignments(conn, run, task_id))) \
            if _c_fix_owed(conn, run, task_id) else None
    if plan_of(conn, root, run)["mode"] not in SINGLE_LEAD_MODES:
        return None
    latest = latest_candidate(conn, run["run_id"], run["plan_version"], task_id)
    vals = [v for v in _validations_in_plan(conn, run, task_id) if latest and v["candidate_id"] == latest["candidate_id"]]
    if not vals or vals[-1]["passed"] or not _fixable(vals[-1]["checks"]):
        return None
    return len(_failed_checks(conn, root, run, task_id))


def _check_finding(root: Path, conn, run, task_id: str) -> dict | None:
    """The latest candidate's failed checks as a finding the lead's prompt can carry. Logs are untrusted:
    a log is used only if its bytes match the digest recorded when the check ran, and only if the
    WHOLE log has no secret pattern or canary; then its tail is the evidence. Mode C: `task_id` may be
    "integration" (the merged candidate a person assigned to this lead)."""
    latest = latest_candidate(conn, run["run_id"], run["plan_version"], task_id)
    if latest is None:
        return None
    row = conn.execute("SELECT results FROM validations WHERE run_id=? AND candidate_id=? AND passed=0"
                       " ORDER BY id DESC LIMIT 1", (run["run_id"], latest["candidate_id"])).fetchone()
    failed = [c for c in recorded_checks(row and row[0]) or [] if c.get("status") == "failed" and c.get("check")]
    if not failed:
        return None
    rd = _run_dir(root, run["run_id"])
    canaries = packets.load_config(root)["canaries"]

    def tail(c):
        if c.get("private_data"):  # ADR-0025: only its metrics.json may reach a model
            return "(log withheld: the check read private data)"
        if not c.get("log") or not c.get("log_sha256"):
            return ""
        try:
            data = (rd / c["log"]).read_bytes()
        except OSError:
            return ""
        if sha256(data) != c["log_sha256"]:
            return "(log withheld: it changed after the check ran)"
        text = data.decode("utf-8", "replace")
        return "(log withheld: it matches a secret pattern or canary)" if packets.has_secret(text, canaries) \
            else text[-1500:]

    def problem(c):  # its text comes from the check's own files: screened like a log
        why = c.get("outputs_problem") or c.get("metrics_problem") or c.get("reproduce_problem")
        if why and c.get("private_data"):  # it may quote what the check wrote (a metric name, a file name)
            return "(details withheld: the check read private data)"
        return why and ("(withheld: it matches a secret pattern or canary)" if packets.has_secret(why, canaries)
                        else why)
    return {"id": "CHECKS", "severity": "blocking", "criterion": "registered checks",
            "location": ", ".join(c["check"] for c in failed),
            "condition": "the runtime ran the project's registered checks on your last candidate",
            "expected": "every check passes", "observed": "; ".join(
                f"{c['check']} failed ({c.get('reason') or 'exit ' + str(c.get('exit_code'))})"
                + (f": {problem(c)}" if problem(c) else "") for c in failed),
            "evidence": " | ".join(tail(c) for c in failed) or "no log", "verify": "run the failed checks"}


def _ready_fails(conn, run, task_id: str) -> list:
    """Mode C: not_ready records of this task under the current plan whose checks a lead can fix (each owes
    one fix call; a check that could not run is an environment problem, never a fix call)."""
    rows = conn.execute("SELECT candidate_id, result, created_at FROM ready_records WHERE run_id=? AND plan_version=?"
                        " AND task_id=? AND status='not_ready' ORDER BY created_at", (run["run_id"], run["plan_version"],
                                                                                      task_id)).fetchall()
    return [r for r in rows if _fixable(json.loads(r["result"])["checks"])]


def fix_assignments(conn, run, task_id: str) -> list:
    """Mode C: a person's answers that assign a failed integration to this task's lead (effect fix_task)."""
    out = []
    for q in conn.execute("SELECT q.options, d.choice, d.created_at, d.question_id FROM questions q JOIN question_decisions"
                          " d USING (run_id, question_id) WHERE q.run_id=? AND q.plan_version=? ORDER BY d.created_at",
                          (run["run_id"], run["plan_version"])):
        opt = next((o for o in json.loads(q["options"]) if o["id"] == q["choice"]), None) or {}
        if (opt.get("effect") or {}).get("fix_task") == task_id:
            out.append(q)
    return out


def _c_fix_owed(conn, run, task_id: str) -> str | None:
    """Mode C: why the task's latest candidate owes a fix: "checks" (its own ready record failed), or
    "integration" (a failed integration was assigned to it after that candidate), else None."""
    latest = latest_candidate(conn, run["run_id"], run["plan_version"], task_id)
    fails = _ready_fails(conn, run, task_id)
    if latest is not None and fails and fails[-1]["candidate_id"] == latest["candidate_id"]:
        return "checks"
    assigned = fix_assignments(conn, run, task_id)
    if not assigned:
        return None
    seq = lambda type_, key, value: max([e["seq"] for e in conn.execute(  # noqa: E731 (event order, not clocks)
        "SELECT seq, payload FROM events WHERE run_id=? AND type=?", (run["run_id"], type_))
        if json.loads(e["payload"]).get(key) == value] or [0])
    answered = seq("question_answered", "question_id", assigned[-1]["question_id"])
    if latest is None or answered > seq("candidate_ready", "candidate_id", latest["candidate_id"]):
        return "integration"
    return None


def _previous_findings(conn, root: Path, run, task_id: str) -> list[dict]:
    jobs = round_jobs(conn, run["run_id"], run["plan_version"]) if run["plan_version"] else []
    found = [f for j in jobs if j["scope_id"] == task_id and j["state"] == "done" for f in _open_findings(conn, root, j)
             if f["id"] not in _disputed(conn, j["job_id"])]  # a disputed finding goes to the next reviewers instead
    if checks_fixes_owed(conn, root, run, task_id) and (cf := _check_finding(root, conn, run, task_id)):
        found.append(cf)
    if run["plan_version"] and plan_of(conn, root, run)["mode"] == "parallel" \
            and _c_fix_owed(conn, run, task_id) == "integration" and (cf := _check_finding(root, conn, run, "integration")):
        found.append({**cf, "id": "INTEGRATION-CHECKS", "condition": "the runtime merged every task's ready candidate "
                      "and ran the registered checks on the result; a person assigned the failure to your task",
                      "location": f"integration: {cf['location']}"})
    return found


def _git_env(wt: Path, *args: str, env: dict, input: bytes | None = None) -> str:
    proc = subprocess.run(["git", "-C", str(wt), "--literal-pathspecs", *args], capture_output=True, input=input,
                          env={**os.environ, **env})
    if proc.returncode != 0:
        raise MaestroError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}", code="git_error")
    return proc.stdout.decode("utf-8", "surrogateescape")


def _staged_paths(wt: Path, env: dict, head: str) -> set[str]:
    """Both sides of every change between `head` and the index named in `env` (renames included)."""
    fields = _git_env(wt, "diff-index", "--cached", "--name-status", "-z", "-M", "--no-ext-diff",
                      "--ignore-submodules=none", head, "--", env=env).split("\0")
    out, i = set(), 0
    while i < len(fields) and fields[i]:
        n = 2 if fields[i][0] in "RC" else 1
        out.update(fields[i + 1:i + 1 + n])
        i += 1 + n
    return out


def commit_exact(wt: Path, approved: list[str], owned, message: str) -> str:
    """Commit exactly `approved` (literal paths, as they are in the worktree now) on the worktree's
    branch, the way decisions.py commits (spec 3.1): a temporary index seeded from HEAD, only those
    paths added, the tree checked (only approved paths, all inside `owned`), then commit-tree and
    update-ref with the expected old tip. The shared index is never reset or used: afterwards only
    the committed paths' entries are set to the committed entries. Returns the new commit."""
    ref = git(wt, "symbolic-ref", "-q", "HEAD").strip()
    head = git(wt, "rev-parse", "--verify", "HEAD^{commit}").strip()
    with tempfile.TemporaryDirectory(prefix="maestro-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git_env(wt, "read-tree", head, env=env)
        _git_env(wt, "add", "-A", "--", *approved, env=env)  # never `add -A .`
        staged = _staged_paths(wt, env, head)
        stray = sorted(p for p in staged if p not in approved or not workspace.in_scope(p, owned))
        if stray or not staged:
            raise MaestroError("staged changes differ from the scope-checked changes; nothing committed",
                               code="scope_violation", staged=sorted(staged), approved=approved, stray=stray)
        tree = _git_env(wt, "write-tree", env=env).strip()
    new = _git_env(wt, "commit-tree", tree, "-p", head, "-m", message, env=RUNTIME_AUTHOR).strip()
    _git_env(wt, "update-ref", "-m", message, ref, new, head, env={})  # fails if the branch moved meanwhile
    # the live index: exactly the committed paths now match the commit (nothing else is touched)
    entries = _git_env(wt, "ls-tree", "-z", "--full-tree", new, "--", *staged, env={}).split("\0")
    present = {e.split("\t", 1)[1]: e for e in entries if e}
    info = b"".join(f"{present[p]}\0".encode("utf-8", "surrogateescape") for p in sorted(present))
    if info:
        _git_env(wt, "update-index", "-z", "--index-info", env={}, input=info)
    if gone := sorted(staged - set(present)):
        _git_env(wt, "update-index", "--force-remove", "--", *gone, env={})
    return new


def task_blockers(conn, run_id: str, task_id: str) -> list[str]:
    """Open/held questions that block `task_id` itself (a worker's question blocks the worker; the run
    still cannot finish while any is open: questions.open_blockers)."""
    from . import questions  # late: questions imports this module
    return questions.blocked_tasks(conn, run_id).get(task_id, [])


def _lead_attempts(conn, run_id: str, task_id: str) -> list[dict]:
    """Every implement invocation of `task_id`, oldest first: {job_id, pv, slot, attempt, outcome, failure}.
    The invocation rows are authoritative; a row without a `lead_calls` reservation (a database or a call
    from before reservations) gets its plan version from its events (else it counts for every plan) and
    its slot from the order of the committed calls before it. Never "no call" while an invocation exists."""
    ev: dict[str, dict] = {}
    for t, payload in conn.execute("SELECT type, payload FROM events WHERE run_id=? AND type IN"
                                   " ('lead_invocation','lead_committed','lead_no_changes')", (run_id,)):
        doc = json.loads(payload)
        ev.setdefault(doc.get("job_id"), {})[t] = doc
    out, committed = [], {}
    for r in conn.execute("SELECT i.job_id, i.ok, i.result, c.plan_version, c.slot, c.attempt FROM invocations i"
                          " LEFT JOIN lead_calls c ON c.job_id=i.job_id WHERE i.run_id=? AND i.method='implement'"
                          " ORDER BY i.id", (run_id,)):
        if not r["job_id"].startswith("lead-") or r["job_id"][5:-9] != task_id:
            continue
        e = ev.get(r["job_id"], {})
        pv = r["plan_version"] or next((d.get("plan_version") for d in e.values() if d.get("plan_version")), None)
        if "lead_committed" in e:
            outcome, failure = "committed", None
        elif "lead_no_changes" in e:
            outcome, failure = "no_changes", None
        elif r["ok"] is None:
            outcome, failure = "in_flight", None
        elif not r["ok"]:
            outcome, failure = "failed", (json.loads(r["result"]) if r["result"] else {}).get("failure") or "unknown"
        else:
            outcome, failure = "uncommitted", None  # the call succeeded; its changes never became a commit
        slot = r["slot"] or committed.get(pv, 0) + 1
        if outcome == "committed":
            committed[pv] = max(committed.get(pv, 0), slot)
        out.append({"job_id": r["job_id"], "pv": pv, "slot": slot, "attempt": r["attempt"], "outcome": outcome,
                    "failure": failure})
    return out


def _disputed(conn, job_id: str) -> set[str]:
    """Findings of this job that owe no fix: disputed by the author, or dismissed by a person's ruling."""
    row = conn.execute("SELECT doc FROM responses WHERE job_id=? AND stale=0", (job_id,)).fetchone()
    out = {x["finding_id"] for x in json.loads(row[0])["responses"] if x["status"] == "disputed"} if row else set()
    return out | _dismissed(conn, job_id)


def _dismissed(conn, job_id: str) -> set[str]:
    """Findings of this job a person dismissed."""
    out = set()
    for (p,) in conn.execute("SELECT e.payload FROM events e JOIN review_jobs j ON j.run_id=e.run_id WHERE j.job_id=?"
                             " AND e.type='findings_dismissed'", (job_id,)):
        out |= {f["finding_id"] for f in json.loads(p)["findings"] if f["job_id"] == job_id}
    return out


def _record_dismissed(conn, run_id: str, jobs, resp, open_ids) -> None:
    """Inside tx: the needs_user findings a person dismissed."""
    _dismiss(conn, run_id, [{"job_id": j["job_id"], "finding_id": r["finding_id"]} for j in jobs
                            for r in resp[j["job_id"]]["responses"]
                            if r["status"] == "needs_user" and r["finding_id"] in open_ids[j["job_id"]]])


def _dismiss(conn, run_id: str, found: list[dict]) -> None:
    """Inside tx: findings a person dismissed, recorded once so later rounds owe nothing for them."""
    if found and not any(f in json.loads(p)["findings"] for (p,) in conn.execute(
            "SELECT payload FROM events WHERE run_id=? AND type='findings_dismissed'", (run_id,)) for f in found):
        store.append_event(conn, run_id, "findings_dismissed", {"findings": found})


def _owes_fix(conn, root: Path, j) -> bool:
    """A done review job with open findings owes its author a fix call, unless the author disputed every one
    of them (a dispute is judged by the next review round of the same candidate, not fixed)."""
    open_ids = {f["id"] for f in _open_findings(conn, root, j)}
    if not open_ids:
        return False
    return not open_ids <= _disputed(conn, j["job_id"])


def lead_slot_status(root: Path, conn, run, task_id: str) -> dict:
    """The task's current slot under the run's plan (1 + review rounds with findings in its scope) and
    its state: owed (with the next attempt), done (committed, or in an approved recovery), in_flight, uncommitted
    (a call succeeded but its changes were never committed), or failed (every attempt failed)."""
    pv = run["plan_version"]
    jobs = conn.execute("SELECT * FROM review_jobs WHERE run_id=? AND plan_version=? AND scope_id=? AND state='done'",
                        (run["run_id"], pv, task_id)).fetchall()
    # one more slot per review round with open findings and per candidate whose checks failed
    slot = 1 + len({j["round"] for j in jobs if _owes_fix(conn, root, j)}) + len(_failed_checks(conn, root, run, task_id))
    if pv and plan_of(conn, root, run)["mode"] == "parallel":  # mode C: failed ready checks, assigned integrations
        slot += len(_ready_fails(conn, run, task_id)) + len(fix_assignments(conn, run, task_id))
    atts = [a for a in _lead_attempts(conn, run["run_id"], task_id) if a["pv"] in (pv, None) and a["slot"] == slot]
    nxt = 1 + max([a["attempt"] or 0 for a in atts] + [len(atts)])
    base = {"slot": slot, "attempt": nxt, "plan_version": pv}
    if _recovery_pin(conn, run["run_id"]):  # the reviewed commit, whoever made it, is what is validated again
        return {**base, "status": "done"}
    if any(a["outcome"] == "committed" for a in atts):
        return {**base, "status": "done"}
    if live := [a for a in atts if a["outcome"] == "in_flight"]:
        return {**base, "status": "in_flight", "job_id": live[-1]["job_id"]}
    if ok := [a for a in atts if a["outcome"] == "uncommitted"]:  # a call succeeded: never another, even on retry
        return {**base, "status": "uncommitted", "job_id": ok[-1]["job_id"]}
    if not atts or atts[-1]["outcome"] == "no_changes":  # after no_changes only a person's decision brings it here
        return {**base, "status": "owed"}
    return {**base, "status": "failed", "job_id": atts[-1]["job_id"], "failure": atts[-1]["failure"]}


def _reserve_lead(root: Path, run_id: str, task_id: str, plan_version: int, retry: bool):
    """Inside the transaction that inserts the invocation row: refuse unless the run is implementing
    under the pinned plan, no open question blocks the task, and its current slot is owed (or failed,
    with an explicit retry). Then record the reservation."""
    def guard(c, job_id: str) -> None:
        run = store.get_run(c, run_id)
        if run["state"] != "implementing":
            raise MaestroError(f"the run is {run['state']}: no lead call", code="invalid_state", state=run["state"])
        if run["plan_version"] != plan_version:
            raise MaestroError(f"plan v{run['plan_version']} replaced v{plan_version}: no lead call under the old plan",
                               code="plan_changed")
        if qs := task_blockers(c, run_id, task_id):
            raise MaestroError(f"open questions block {task_id}", code="waiting_for_question", questions=qs,
                               tasks=[task_id])
        st = lead_slot_status(root, c, run, task_id)
        if st["status"] == "failed" and retry:
            store.append_event(c, run_id, "lead_retry_selected", {"task_id": task_id, "slot": st["slot"],
                                                                  "attempt": st["attempt"],
                                                                  "previous_job_id": st["job_id"],
                                                                  "failure": st["failure"]})
        elif st["status"] == "failed":
            raise MaestroError(f"the lead call {st['job_id']} of {task_id} failed ({st['failure']}); it is never "
                               "repeated automatically", code="lead_call_failed", failure=st["failure"],
                               job_id=st["job_id"], next_command=f"{FLOW} drive {run_id} --retry-failed-lead")
        elif st["status"] == "in_flight":
            raise MaestroError(f"a lead call of {task_id} has no recorded result (killed, or still running); check "
                               "the worktree before anything calls the lead again", code="lead_call_in_flight",
                               job_id=st["job_id"])
        elif st["status"] == "uncommitted":
            raise MaestroError(f"the lead call {st['job_id']} of {task_id} succeeded but its changes were not committed "
                               "(scope violation or an interrupted commit); no new call is made: fix or discard the "
                               "worktree changes", code="lead_not_committed", job_id=st["job_id"])
        elif st["status"] == "done":
            raise MaestroError(f"{task_id} owes no lead call (slot {st['slot']} is done)", code="lead_not_owed")
        c.execute("INSERT INTO lead_calls VALUES (?,?,?,?,?,?,?)",
                  (run_id, plan_version, task_id, st["slot"], st["attempt"], job_id, store.now()))
    return guard


def lead_implement(root: Path, conn, run_id: str, task_id: str, plan_version: int | None = None,
                   retry: bool = False, on_started=None) -> dict:
    """Headless lead step: the role's adapter edits the worktree (real leads never commit), then the
    runtime checks the scope of the actual Git changes and commits them under its own identity.
    The call is reserved (`lead_calls`) in the transaction that inserts its invocation row, under the
    pinned `plan_version` (default: the run's now); see _reserve_lead. `retry` allows one more attempt
    of a failed slot. Events carry the plan version; `lead_committed` marks a landed commit."""
    run = store.get_run(conn, run_id)
    plan_version = run["plan_version"] if plan_version is None else plan_version
    plan = plan_of(conn, root, run)
    task = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
    if task is not None:  # before the worktree, packet or any transition (unknown task: start_task says so)
        _check_roles(conn, root, run, [f"{task['owner']}_lead"])
    st = start_task(root, conn, run_id, task_id)
    if st["state"] != "implementing":
        raise MaestroError(f"lead can implement only while implementing (state {st['state']})",
                           code="invalid_state")
    run = store.get_run(conn, run_id)

    def fixes_capped(c):  # before the prompt, and again inside the reservation's transaction
        fails = checks_fixes_owed(c, root, store.get_run(c, run_id), task_id)
        if fails is not None and fails > _limits(c, run_id, plan)[0]:
            raise MaestroError(f"the checks of {task_id} failed {fails} times; the round cap allows no more fix "
                               "calls", code="checks_not_passed", next_command=next_command(c, run_id))
    fixes_capped(conn)
    prompt = prompts.lead(packets.load_packet(conn, root, run_id, st["packet_id"]), task,
                          _previous_findings(conn, root, run, task_id))
    if task.get("controller") != "interactive" and len(prompt.encode("utf-8")) > ARGV_PROMPT_MAX:
        # headless CLIs take the prompt as one argv element (ADR-0016)
        raise MaestroError(f"the lead prompt is {len(prompt.encode('utf-8'))} bytes, over the {ARGV_PROMPT_MAX}-byte"
                           " argv limit; lower [packets] token_budget or trim the context documents",
                           code="prompt_too_large")
    job_id = f"lead-{task_id}-{uuid.uuid4().hex[:8]}"
    reserve = _reserve_lead(root, run_id, task_id, plan_version, retry)
    cfg, wt = role_cfg(conn, root, run, st["role"]), Path(st["worktree"])
    pre_tree = git(wt, "rev-parse", "HEAD^{tree}").strip()  # before the reservation: a git error reserves nothing
    name = _adapter_name(conn, root, run, st["role"])
    try:
        inv_id, attempt_id, n = _start_invocation(conn, run_id, job_id, "implement", st["role"], name,
                                                  real_cap(conn, root, run_id),
                                                  guard=lambda c: (fixes_capped(c), reserve(c, job_id)))
    except MaestroError as e:
        if e.code != "real_call_cap":
            raise
        with store.tx(conn):
            if store.get_run(conn, run_id)["state"] == "implementing":
                store.apply_transition(conn, run_id, "decision_required", {"reason": "real_call_cap", **e.details})
        raise MaestroError(str(e), code="real_call_cap", next_command=next_command(conn, run_id),
                           **e.details) from None
    if on_started is not None:  # the call is reserved and recorded: the work has really started
        on_started("lead", {"task_id": task_id, "job_id": job_id, "role": st["role"]})
    res = _invoke(root, name, cfg, "implement", n, job_id, attempt_id, wt,
                  lambda a: a.implement(wt, Path(st["packet_dir"]), cfg, prompt=prompt,
                                        out_dir=_run_dir(root, run_id) / "lead" / task_id / "attempts",
                                        job_id=job_id, budget=_budget(root), attempt_id=attempt_id),
                  controller=task.get("controller"))
    with store.tx(conn):
        _finish_invocation(conn, inv_id, res)
        store.append_event(conn, run_id, "lead_invocation", {"job_id": job_id, "role": st["role"], "ok": res.ok,
                                                             "failure": res.failure, "task_id": task_id,
                                                             "plan_version": run["plan_version"]})
    if not res.ok:
        raise MaestroError(f"lead implementation failed: {res.failure}", code="implement_failed",
                           failure=res.failure, detail=res.failure_detail)
    from . import workers  # late: workers imports integration, which imports this module
    workers.run(root, conn, run, task, st, wt, job_id)  # runtime-managed workers the lead asked for (P1-2)
    check = workspace.scope_check(root, task_id, run["base_sha"], task["owned_paths"], worktree=wt)
    if check["violations"]:  # nothing is committed; the worktree is left for the lead to fix
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_scope_violation",
                               {"job_id": job_id, "paths": sorted({v["path"] for v in check["violations"]})})
        raise MaestroError("the lead changed files outside its owned paths", code="scope_violation",
                           violations=check["violations"])
    approved = sorted({c["path"] for c in check["uncommitted"]})
    if not approved and git(wt, "rev-parse", f"{check['candidate_sha']}^{{tree}}").strip() != pre_tree:
        # the lead committed its own work (in scope: checked above); an empty or message-only commit earns nothing
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_committed", {"job_id": job_id, "task_id": task_id,
                                                                "commit": check["candidate_sha"],
                                                                "plan_version": run["plan_version"],
                                                                "committed_by": "lead"})
        return {**st, "job_id": job_id, "call": n, "commit": check["candidate_sha"],
                "usage": res.usage, "usage_reason": res.usage_reason}
    if not approved:
        # a lead call that changed nothing must not buy another review of the same code
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_no_changes", {"job_id": job_id, "role": st["role"], "task_id": task_id,
                                                                 "plan_version": run["plan_version"]})
            if store.get_run(conn, run_id)["state"] == "implementing":
                store.apply_transition(conn, run_id, "decision_required",
                                       {"reason": "lead_no_changes", "job_id": job_id})
        raise MaestroError("the lead call changed no files; nothing new to review", code="lead_no_changes",
                           job_id=job_id, next_command=next_command(conn, run_id))
    try:
        commit = commit_exact(wt, approved, task["owned_paths"], f"maestro: {task_id} lead changes")
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_committed", {"job_id": job_id, "task_id": task_id, "commit": commit,
                                                                "plan_version": run["plan_version"]})
    except MaestroError as e:
        if e.code == "scope_violation":
            with store.tx(conn):
                store.append_event(conn, run_id, "lead_scope_violation", {"job_id": job_id, "paths": e.details["stray"],
                                                                          "reason": "staged index mismatch"})
        raise
    check = workspace.scope_check(root, task_id, run["base_sha"], task["owned_paths"], worktree=wt)
    if not check["ok"]:
        raise MaestroError("worktree not clean and in scope after the runtime commit", code="scope_violation",
                           violations=check["violations"], uncommitted=check["uncommitted"])
    return {**st, "job_id": job_id, "call": n, "commit": check["candidate_sha"],
            "usage": res.usage, "usage_reason": res.usage_reason}
