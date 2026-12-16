"""A/B review loop (spec §4.3, §4.4): candidate freeze and registered checks, the unique review
job run by a detached worker, long-poll `wait`, `respond`, recovery of interrupted jobs, and the
headless lead step used by `flow demo`.

Single-lead modes only (claude_lead / codex_lead). Mode C (parallel) is not implemented here.

Config (`orchestration/config.toml`):
    [checks.<id>]  command = ["argv", ...]   # absent command -> recorded as "not_run" (never "passed")
                   timeout_seconds = 600
    [adapters]     mode = "fake" | "real"     # env MAESTRO_ADAPTERS overrides; default "real".
                                              # Read once, at the run's first submit, and pinned in
                                              # its routing snapshot (run_mode); never re-read mid-run.
                   scenario = "path.json"     # fake scenario, repo-relative; env MAESTRO_FAKE_SCENARIO
    [review]       wait_seconds = 60, timeout_seconds = 1800, max_usd = <float, claude only>

Fake scenario JSON: {"<role>": step, "<role>#<n>": step} (see adapters/fake.py for steps). Call
numbers come from the invocations table, so they survive the detached worker and restarts.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from dataclasses import asdict
from pathlib import Path

from . import MaestroError
from . import memory_bridge, packets, prompts, store, workspace
from .adapters import ADAPTERS, FINDINGS_SCHEMA, Budget, FakeAdapter
from .adapters.base import new_result
from .artifacts import canonical_json, pretty_json, sha256, write_once
from . import model_registry as mr
from .context import git
from .spec import SINGLE_LEAD_MODES

FLOW = "./dev/flow"
DEFAULT_WAIT = 60
RETRY_AFTER = (0, 30, 60, 120)   # proposed extra wait after repeated short running returns
SPAWN_GRACE_S = 30               # a queued job without a pid is presumed starting this long
STATUSES = ("fixed", "disputed", "needs_user")
DEFAULT_MAX_REAL_CALLS = 6          # per run; `[review] max_real_calls` (spec §4.3, ADR-0002 rule 2)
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


def wait_seconds(root: Path) -> float:
    v = config(root).get("review", {}).get("wait_seconds", DEFAULT_WAIT)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        raise MaestroError("[review] wait_seconds must be a positive number", code="invalid_config")
    return v


def _budget(root: Path) -> Budget:
    r = config(root).get("review", {})
    return Budget(timeout_s=r.get("timeout_seconds", 1800), max_usd=r.get("max_usd"))


def _run_dir(root: Path, run_id: str) -> Path:
    return root / ".maestro" / "runs" / run_id


def _frozen_json(conn, root: Path, run_id: str, rel: str) -> dict:
    digest = store.artifact_sha(conn, run_id, rel)
    path = _run_dir(root, run_id) / rel
    if digest is None or not path.is_file() or sha256(path.read_bytes()) != digest:
        raise MaestroError(f"{rel} is missing or does not match its recorded hash", code="artifact_missing",
                           path=rel)
    return json.loads(path.read_bytes())


def plan_of(conn, root: Path, run) -> dict:
    if run["plan_version"] is None:
        raise MaestroError("the run has no submitted plan", code="no_plan")
    return _frozen_json(conn, root, run["run_id"], f"plan-v{run['plan_version']}.json")


def lead_task(plan: dict) -> dict:
    if plan["mode"] not in SINGLE_LEAD_MODES:
        raise MaestroError(f"mode {plan['mode']!r}: only claude_lead/codex_lead are implemented",
                           code="mode_not_implemented")
    return plan["tasks"][0]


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


def _adapter(root: Path, name: str, role: str, method: str, call_no: int):
    """`name` is the invocation row's adapter; call_no comes from _start_invocation."""
    if name == FakeAdapter.name:
        fake = FakeAdapter(_scenario(root))
        fake._n[(method, role)] = call_no - 1  # the adapter adds 1 for this call
        return fake
    return ADAPTERS[name]


def _invoke(root: Path, name: str, cfg: dict, method: str, call_no: int, job_id: str, attempt_id: str,
            cwd: Path, call):
    """Run `call(adapter)`. Any exception becomes a failed result, so the invocation row is
    always finished (never left in flight by an adapter bug)."""
    try:
        return call(_adapter(root, name, cfg["role"], method, call_no))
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


def _start_invocation(conn, run_id, job_id, method, role, adapter, cap: int | None = None) -> tuple[int, str, int]:
    """Insert the invocation row and allocate its per-(run, role, method) call number in one tx.
    With a cap, refuse (`real_call_cap`) instead of inserting once the run's real calls reach it."""
    attempt_id = f"A-{uuid.uuid4().hex[:12]}"
    with store.tx(conn):
        if cap is not None:
            used = conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND adapter!='fake'",
                                (run_id,)).fetchone()[0]
            if used >= cap:
                raise MaestroError(f"real-call cap reached ({used}/{cap})", code="real_call_cap",
                                   used=used, cap=cap)
        inv_id = conn.execute("INSERT INTO invocations (run_id, job_id, attempt_id, method, role, adapter,"
                              " created_at) VALUES (?,?,?,?,?,?,?)",
                              (run_id, job_id, attempt_id, method, role, adapter, store.now())).lastrowid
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
                      f"tasks/{task_id}/candidates/{cand['candidate_id']}", seq, store.now()))
    return True


def _extra(conn, run_id: str, key: str) -> int:
    rows = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='run_decision_recorded'",
                        (run_id,)).fetchall()
    return sum(json.loads(r[0]).get(key, 0) for r in rows)


def _limits(conn, run_id: str, plan: dict) -> tuple[int, int]:
    extra = _extra(conn, run_id, "extra_review_rounds")
    per_round = sum(1 for s in plan["review_slots"] if s["required"])
    b = plan["budget"]
    return b["max_review_rounds"] + extra, b["max_review_calls"] + extra * per_round


def _job_dir(root: Path, j) -> Path:
    return (_run_dir(root, j["run_id"]) / "reviews" / j["scope_id"] / j["reviewer"] / j["review_slot_id"]
            / j["phase"] / j["job_id"])


def job_view(j) -> dict:
    return {k: j[k] for k in ("job_id", "state", "round", "scope_id", "reviewer", "review_slot_id", "phase",
                              "role", "level", "candidate_id", "plan_version", "packet_id", "attempts",
                              "result_ref", "failure", "failure_detail", "poll_count")}


# --- liveness and reconciliation ----------------------------------------------------------------

def _alive(pid: int) -> bool:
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
        for r in dead:  # only the worker we observed: a restarted job has a new pid/attempt
            cur = conn.execute("UPDATE review_jobs SET state='interrupted', updated_at=? WHERE job_id=? AND state=?"
                               " AND pid IS ? AND attempts=? AND heartbeat_at IS ?",
                               (store.now(), r["job_id"], r["state"], r["pid"], r["attempts"], r["heartbeat_at"]))
            if cur.rowcount:
                done.append(r["job_id"])
                store.append_event(conn, run_id, "review_job_interrupted",
                                   {"job_id": r["job_id"], "pid": r["pid"], "attempt": r["attempts"],
                                    "reason": "worker process gone"})
        live = conn.execute("SELECT COUNT(*) FROM review_jobs WHERE run_id=? AND state IN ('queued','running')",
                            (run_id,)).fetchone()[0]
        if done and not live and store.get_run(conn, run_id)["state"] == "reviewing":
            store.apply_transition(conn, run_id, "external_result_unknown", {"jobs": done})
    return done


# --- the worker ---------------------------------------------------------------------------------

def spawn(root: Path, conn, run_id: str, job_id: str) -> int:
    """Start `python -m maestro.cli _run-job` detached (own session, stdin closed)."""
    j = job(conn, run_id, job_id)
    d = _job_dir(root, j)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "worker.log", "ab") as log:
        proc = subprocess.Popen([sys.executable, "-m", "maestro.cli", "_run-job", run_id, job_id],
                                cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    with store.tx(conn):
        conn.execute("UPDATE review_jobs SET pid=?, updated_at=? WHERE job_id=? AND state='queued'",
                     (proc.pid, store.now(), job_id))
    return proc.pid


def _materialized(conn, root: Path, j) -> Path:
    pk = packets.load_packet(conn, root, j["run_id"], j["packet_id"])
    dest = _job_dir(root, j) / "packet"
    if dest.exists():
        try:
            packets.verify_materialized(pk, dest)
            return dest
        except MaestroError:
            shutil.rmtree(dest)  # our own scratch copy from a killed attempt
    packets.materialize(pk, dest)
    return dest


def run_job(root: Path, conn, run_id: str, job_id: str) -> dict:
    """Body of the hidden `_run-job` command (the detached worker)."""
    with store.tx(conn):
        j = job(conn, run_id, job_id)
        if j["state"] != "queued":
            return {"job_id": job_id, "state": j["state"], "skipped": True}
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


def _run_claimed(root: Path, conn, run_id: str, j) -> dict:
    job_id = j["job_id"]
    run = store.get_run(conn, run_id)
    cfg = role_cfg(conn, root, run, j["role"])
    packet_dir = _materialized(conn, root, j)
    prompt = prompts.reviewer(packets.load_packet(conn, root, run_id, j["packet_id"]))
    try:
        name = _adapter_name(conn, root, run, j["role"])
        inv_id, attempt_id, n = _start_invocation(conn, run_id, job_id, "review", j["role"], name,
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
    res = _invoke(root, name, cfg, "review", n, job_id, attempt_id, packet_dir,
                  lambda a: a.review(packet_dir, FINDINGS_SCHEMA, cfg, _budget(root), prompt=prompt,
                                     out_dir=_job_dir(root, j) / "attempts", job_id=job_id,
                                     attempt_id=attempt_id))
    if res.ok:
        ids = [f["id"] for f in res.payload["findings"]]
        if len(ids) != len(set(ids)):
            res.fail("schema_violation", f"duplicate finding ids: {ids}")
    rel = str((_job_dir(root, j) / "findings.json").relative_to(_run_dir(root, run_id)))
    with store.tx(conn):
        _finish_invocation(conn, inv_id, res)
        if not res.ok:
            conn.execute("UPDATE review_jobs SET state='failed', failure=?, failure_detail=?, updated_at=?"
                         " WHERE job_id=?", (res.failure, res.failure_detail, store.now(), job_id))
            store.append_event(conn, run_id, "review_job_failed",
                               {"job_id": job_id, "failure": res.failure, "attempt_id": res.attempt_id})
            return {"job_id": job_id, "state": "failed", "failure": res.failure}
        doc = {"schema_version": 1, "job_id": job_id, "candidate_id": j["candidate_id"],
               "scope_id": j["scope_id"], "reviewer": j["reviewer"], "round": j["round"],
               "attempt_id": res.attempt_id, "findings": res.payload["findings"]}
        # The DB record is authoritative: a file left unrecorded by a crashed attempt is replaced.
        store.freeze(conn, run_id, _run_dir(root, run_id), rel, pretty_json(doc))
        conn.execute("UPDATE review_jobs SET state='done', result_ref=?, failure=NULL, failure_detail=NULL,"
                     " updated_at=? WHERE job_id=?", (rel, store.now(), job_id))
        store.append_event(conn, run_id, "review_job_done",
                           {"job_id": job_id, "result_ref": rel, "findings": len(doc["findings"]),
                            "blocking": sum(f["severity"] == "blocking" for f in doc["findings"])})
        _maybe_stored(conn, root, run_id, j)
    return {"job_id": job_id, "state": "done", "result_ref": rel}


def _maybe_stored(conn, root: Path, run_id: str, j) -> None:
    """Inside tx: reviewing -> responding once every job of the job's round is done."""
    run = store.get_run(conn, run_id)
    if run["state"] != "reviewing" or run["plan_version"] != j["plan_version"]:
        return
    jobs = round_jobs(conn, run_id, j["plan_version"], j["round"])
    current = round_jobs(conn, run_id, j["plan_version"])[0]["round"]
    if j["round"] == current and all(x["state"] == "done" for x in jobs):
        store.apply_transition(conn, run_id, "reviews_stored",
                               {"round": j["round"], "jobs": [x["job_id"] for x in jobs],
                                "result_refs": [x["result_ref"] for x in jobs]})
        _evaluate(conn, root, run_id)  # responses that arrived while another job was still running


# --- request a review ---------------------------------------------------------------------------

def _checkout(root: Path, run_id: str, cand: dict) -> Path:
    """A run-owned detached checkout of exactly the frozen candidate commit (discarded after use)."""
    d = _run_dir(root, run_id) / "validations" / cand["candidate_id"] / f"tree-{uuid.uuid4().hex[:8]}"
    d.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-q", "--detach", "--", str(d), cand["candidate_sha"])
    return d


def _discard(root: Path, tree: Path) -> None:
    git(root, "worktree", "remove", "--force", "--", str(tree))


def _run_checks(root: Path, run_id: str, cand: dict, check_ids, tree: Path) -> list[dict]:
    """Run registered checks in `tree` (the frozen checkout), then verify the tree is unchanged."""
    if not check_ids:
        return [{"check": None, "candidate_sha": cand["candidate_sha"], "status": "not_run",
                 "reason": "the plan registers no checks"}]
    cfg = config(root).get("checks", {})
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
        log = log_dir / f"{cid}-{uuid.uuid4().hex[:8]}.log"
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, cwd=tree, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=entry.get("timeout_seconds", 600),
                                  env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except FileNotFoundError:
            out.append({**res, "status": "not_run", "reason": f"executable not found: {cmd[0]}"})
            continue
        except subprocess.TimeoutExpired:
            out.append({**res, "status": "failed", "reason": "timeout", "exit_code": None})
            continue
        log.write_bytes(proc.stdout + b"\n--- stderr ---\n" + proc.stderr)
        out.append({**res, "status": "passed" if proc.returncode == 0 else "failed",
                    "exit_code": proc.returncode, "duration_s": round(time.monotonic() - t0, 3),
                    "log": str(log.relative_to(_run_dir(root, run_id)))})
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


def _pinned(conn, run_id: str, versions: tuple, states=("validating",)):
    """Inside tx: the run must still be on the versions (and in a state) this request started with."""
    run = store.get_run(conn, run_id)
    if (run["plan_version"], run["brief_version"]) != versions or run["state"] not in states:
        raise MaestroError(f"run changed concurrently (state {run['state']}, plan v{run['plan_version']}); retry",
                           code="version_conflict", state=run["state"], plan_version=run["plan_version"])
    return run


def _validation_failed(conn, run_id: str, versions: tuple, payload: dict) -> dict:
    with store.tx(conn):
        _pinned(conn, run_id, versions)
        store.apply_transition(conn, run_id, "validation_failed", payload)
    return {"run_id": run_id, "state": "implementing", "job_id": None, **payload,
            "next_command": f"{FLOW} review {run_id}"}


def request_review(root: Path, conn, run_id: str) -> dict:
    """`flow review ID` (A/B). The plan/brief versions read here are pinned: every later
    transaction re-checks them, so a stale request never schedules under a newer plan."""
    run = store.get_run(conn, run_id)
    versions = (run["plan_version"], run["brief_version"])
    plan = plan_of(conn, root, run)
    task = lead_task(plan)
    state = run["state"]
    current = round_jobs(conn, run_id, run["plan_version"])
    if state not in ("implementing", "validating"):
        if current:  # same request -> the job already started
            return _jobs_out(run_id, store.get_run(conn, run_id)["state"], current, existing=True)
        raise MaestroError(f"review needs an implementing run (state {state})", code="invalid_state",
                           state=state, next_command=next_command(conn, run_id))
    slots = [s for s in plan["review_slots"] if s["required"] and s["scope_id"] == task["task_id"]]
    if multi := [s["slot_id"] for s in slots if len(s["phases"]) > 1]:
        raise MaestroError(f"required slots with several phases are not implemented yet: {multi} "
                           "(only one phase per required slot runs; ADR-0005 R5)",
                           code="phase_not_implemented", slots=multi)
    _check_roles(conn, root, run, [f"{s['reviewer']}_reviewer" for s in slots])
    wt = root / ".maestro" / "worktrees" / run_id / task["task_id"]
    if not wt.is_dir():
        raise MaestroError("the lead has no worktree yet", code="no_worktree",
                           next_command=f"{FLOW} context {run_id} --task {task['task_id']}")
    rd = _run_dir(root, run_id)
    frozen = workspace.freeze_candidate(root, rd, run_id, task["task_id"], run["base_sha"], wt,
                                        task["owned_paths"])  # leftover/out-of-scope -> paths, no job
    cand = frozen["candidate"]
    cdir = f"tasks/{task['task_id']}/candidates/{cand['candidate_id']}"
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
        return _validate_and_schedule(root, conn, run, versions, plan, task, slots, cand, tree,
                                      (rd / cdir / "change.diff").read_bytes().decode("utf-8", "replace"))
    finally:
        _discard(root, tree)


def _validate_and_schedule(root, conn, run, versions, plan, task, slots, cand, tree, diff) -> dict:
    run_id = run["run_id"]
    checks = _run_checks(root, run_id, cand, plan["integration"]["checks"], tree)
    passed = all(c["status"] == "passed" for c in checks)
    with store.tx(conn):
        _pinned(conn, run_id, versions)
        conn.execute("INSERT INTO validations (run_id, candidate_id, passed, results, created_at) VALUES (?,?,?,?,?)",
                     (run_id, cand["candidate_id"], int(passed), json.dumps(checks), store.now()))
        store.append_event(conn, run_id, "validation_recorded",
                           {"candidate_id": cand["candidate_id"], "passed": passed,
                            "checks": [{k: c.get(k) for k in ("check", "status", "exit_code", "reason")}
                                       for c in checks]})
    base = {"candidate_id": cand["candidate_id"], "candidate_sha": cand["candidate_sha"], "checks": checks}
    if not passed:
        return _validation_failed(conn, run_id, versions, {**base, "reason": "checks_not_passed"})

    max_rounds, max_calls = _limits(conn, run_id, plan)
    rounds_used = conn.execute("SELECT COALESCE(MAX(round), 0) FROM review_jobs WHERE run_id=? AND plan_version=?",
                               (run_id, versions[0])).fetchone()[0]
    calls_used = conn.execute("SELECT COUNT(*) FROM review_jobs WHERE run_id=? AND plan_version=?",
                              (run_id, versions[0])).fetchone()[0]
    if rounds_used + 1 > max_rounds or calls_used + len(slots) > max_calls:
        info = {**base, "reason": "review_budget_exhausted", "rounds_used": rounds_used,
                "max_review_rounds": max_rounds, "calls_used": calls_used, "max_review_calls": max_calls}
        with store.tx(conn):
            _pinned(conn, run_id, versions)
            store.apply_transition(conn, run_id, "decision_required", info)
        return {"run_id": run_id, "state": "needs_decision", "job_id": None, **info,
                "next_command": f"{FLOW} decide {run_id} --file FILE"}

    files = sorted({c["path"] for c in cand["changes"] if c["kind"] not in ("D", "R-from", "C-from")})
    evidence = {"checks.json": json.dumps(checks, indent=2) + "\n"}
    specs = []
    for s in slots:
        phase = s["phases"][0]  # exactly one phase (multi-phase slots are refused above)
        level = "L0" if s["mode"] == "blind" and phase == "initial" else s["level"]
        role = f"{s['reviewer']}_reviewer"
        mem = _memory(conn, root, run, role=role, level=level, destination=s["reviewer"],
                      task_id=task["task_id"], job_id=f"review-{s['slot_id']}", query=task["deliverable"])
        pk = packets.build_packet(conn, root, run_id, task_id=task["task_id"], role=f"reviewer:{s['slot_id']}:{phase}",
                                  level=level, destination=s["reviewer"], memory=mem,
                                  candidate={"root": tree, "commit": cand["candidate_sha"], "diff": diff,
                                             "files": files, "claims": None, "evidence": evidence})
        if pk["status"] != "ready":
            return _validation_failed(conn, run_id, versions,
                                      {**base, "reason": "packet_blocked", "slot_id": s["slot_id"],
                                       "packet": {k: pk.get(k) for k in ("code", "missing", "secrets")}})
        specs.append((s, phase, level, role, pk["packet_id"]))

    with store.tx(conn):
        _pinned(conn, run_id, versions)
        ts, now = time.time(), store.now()
        for s, phase, level, role, packet_id in specs:
            conn.execute("INSERT INTO review_jobs (job_id, run_id, brief_version, plan_version, candidate_id, round,"
                         " scope_id, reviewer, review_slot_id, phase, role, level, packet_id, state, created_ts,"
                         " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)",
                         ("j-" + uuid.uuid4().hex[:12], run_id, versions[1], versions[0],
                          cand["candidate_id"], rounds_used + 1, task["task_id"], s["reviewer"], s["slot_id"],
                          phase, role, level, packet_id, ts, now, now))
        jobs = round_jobs(conn, run_id, versions[0], rounds_used + 1)
        store.apply_transition(conn, run_id, "validation_passed",
                               {**{k: base[k] for k in ("candidate_id", "candidate_sha")},
                                "round": rounds_used + 1, "jobs": [j["job_id"] for j in jobs]})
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
    return _frozen_json(conn, root, j["run_id"], j["result_ref"])["findings"]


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
    if (doc["scope_id"], doc["candidate_id"]) != (j["scope_id"], j["candidate_id"]):
        raise MaestroError("scope_id/candidate_id do not match the review job", code="response_mismatch",
                           expected={"scope_id": j["scope_id"], "candidate_id": j["candidate_id"]})
    ids = [f["id"] for f in _findings(conn, root, j)]
    seen = []
    for r in doc["responses"]:
        if not isinstance(r, dict) or r.get("finding_id") not in ids or r.get("status") not in STATUSES:
            raise MaestroError(f"bad response entry {r!r}: finding_id must be one of {ids}, status one of "
                               f"{list(STATUSES)}", code="invalid_response")
        if r["finding_id"] in seen:
            raise MaestroError(f"two responses for {r['finding_id']}", code="invalid_response")
        seen.append(r["finding_id"])
    if missing := [i for i in ids if i not in seen]:
        raise MaestroError(f"required responses missing for {missing}", code="missing_responses", missing=missing)
    run = store.get_run(conn, run_id)
    job_plan = _frozen_json(conn, root, run_id, f"plan-v{j['plan_version']}.json")
    author = next(t["owner"] for t in job_plan["tasks"] if t["task_id"] == j["scope_id"])
    latest = latest_candidate(conn, run_id, j["plan_version"], j["scope_id"])
    cur = round_jobs(conn, run_id, run["plan_version"])
    stale = (j["plan_version"] != run["plan_version"] or latest is None
             or latest["candidate_id"] != j["candidate_id"] or not cur or j["round"] != cur[0]["round"])
    data = canonical_json(doc)
    with store.tx(conn):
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
    task = lead_task(plan)
    planned = {(sl["slot_id"], ph) for sl in plan["review_slots"]
               if sl["required"] and sl["scope_id"] == task["task_id"] for ph in sl["phases"]}
    have = {(j["review_slot_id"], j["phase"]) for j in jobs if j["state"] == "done"}
    if not jobs or not planned <= have or any(j["job_id"] not in resp for j in jobs):
        return  # a required result or response is missing
    statuses = [r["status"] for j in jobs for r in resp[j["job_id"]]["responses"]]
    max_rounds, _ = _limits(conn, run_id, plan)
    round_ = jobs[0]["round"]
    info = {"round": round_, "statuses": statuses}
    if "needs_user" in statuses and not decided:
        store.apply_transition(conn, run_id, "decision_required", {**info, "reason": "needs_user"})
    elif statuses:
        if round_ < max_rounds:
            store.apply_transition(conn, run_id, "rework_required", info)
        else:
            store.apply_transition(conn, run_id, "decision_required", {**info, "reason": "review_budget_exhausted"})
    else:
        latest = latest_candidate(conn, run_id, run["plan_version"], task["task_id"])
        val = conn.execute("SELECT passed FROM validations WHERE run_id=? AND candidate_id=? ORDER BY id DESC LIMIT 1",
                           (run_id, latest["candidate_id"])).fetchone()
        blocking = [f["id"] for j in jobs for f in _findings(conn, root, j) if f["severity"] == "blocking"]
        from . import questions  # late: questions imports this module
        if all(j["candidate_id"] == latest["candidate_id"] for j in jobs) and val and val[0] and not blocking \
                and not questions.plan_tasks_blocked(conn, root, run):  # required questions answered first
            store.apply_transition(conn, run_id, "completion_verified",
                                   {**info, "candidate_id": latest["candidate_id"],
                                    "candidate_sha": latest["candidate_sha"]})


# --- decisions (run scope) and resume -----------------------------------------------------------

def decide_run(root: Path, conn, run_id: str, doc, question: str | None = None) -> dict:
    """Run-scope decision: {"decision": str, "extra_review_rounds"?: int, "extra_real_calls"?: int}.
    Resolves needs_decision."""
    if not isinstance(doc, dict) or not isinstance(doc.get("decision"), str) or not doc["decision"].strip():
        raise MaestroError("decision file needs a non-empty 'decision' string", code="invalid_decision")
    for key in ("extra_review_rounds", "extra_real_calls"):
        v = doc.get(key, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise MaestroError(f"{key} must be a non-negative integer", code="invalid_decision")
    extra = doc.get("extra_review_rounds", 0)
    data = pretty_json({"schema_version": 1, "question": question, **doc})
    rel = f"decisions/run-{sha256(data)[:16]}.json"
    with store.tx(conn):
        run = store.get_run(conn, run_id)
        if store.artifact_sha(conn, run_id, rel):
            return {"run_id": run_id, "state": run["state"], "path": rel, "idempotent": True}
        digest, _ = write_once(_run_dir(root, run_id) / rel, data)
        store.record_artifact(conn, run_id, rel, digest)
        store.append_event(conn, run_id, "run_decision_recorded",
                           {"path": rel, "sha256": digest, "question": question, "extra_review_rounds": extra,
                            "extra_real_calls": doc.get("extra_real_calls", 0)})
        if run["state"] == "needs_decision":
            store.apply_transition(conn, run_id, "decision_resolved", {"path": rel})
            _evaluate(conn, root, run_id, decided=True)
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
    requeued = []
    with store.tx(conn):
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
            return {**out, "state": store.get_run(conn, run_id)["state"], "resumed": found, "no_result": missing,
                    "next_command": f"{FLOW} resume {run_id} --restart" if missing else next_command(conn, run_id)}
        _check_roles(conn, root, run, sorted({j["role"] for j in stuck}))  # under the pinned mode
        for j in stuck:
            cur = conn.execute("UPDATE review_jobs SET state='queued', pid=NULL, failure=NULL, failure_detail=NULL,"
                               " created_ts=?, updated_at=? WHERE job_id=? AND state=? AND attempts=? AND pid IS ?",
                               (time.time(), store.now(), j["job_id"], j["state"], j["attempts"], j["pid"]))
            if cur.rowcount:
                requeued.append(j["job_id"])
        if requeued and run["state"] == "interrupted":
            store.apply_transition(conn, run_id, "resume_selected", {"choice": "restart", "jobs": requeued})
    for job_id in requeued:
        spawn(root, conn, run_id, job_id)
    return {**out, "state": "reviewing", "resumed": requeued,
            "next_command": f"{FLOW} review {run_id} --wait --job {stuck[0]['job_id']}"}


def next_command(conn, run_id: str) -> str | None:
    run = store.get_run(conn, run_id)
    s = run["state"]
    jobs = round_jobs(conn, run_id, run["plan_version"]) if run["plan_version"] else []
    if s == "specified":
        return f"{FLOW} context {run_id} --task TASK"
    if s in ("implementing", "validating"):
        return f"{FLOW} review {run_id}"
    if s == "reviewing":
        pending = [j for j in jobs if j["state"] != "done"]
        if any(j["state"] in ("failed", "interrupted") for j in pending):
            return f"{FLOW} resume {run_id} --restart"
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


def _previous_findings(conn, root: Path, run, task_id: str) -> list[dict]:
    jobs = round_jobs(conn, run["run_id"], run["plan_version"]) if run["plan_version"] else []
    return [f for j in jobs if j["scope_id"] == task_id and j["state"] == "done" for f in _findings(conn, root, j)]


def _stage(wt: Path, paths: list[str]) -> None:
    git(wt, "add", "-A", "--", *(f":(literal){p}" for p in paths))


def _staged_paths(wt: Path) -> set[str]:
    """Both sides of every staged change (renames included), from `git diff --cached -z -M`."""
    fields = git(wt, "diff", "--cached", "--name-status", "-z", "-M", "--no-ext-diff").split("\0")
    out, i = set(), 0
    while i < len(fields) and fields[i]:
        n = 2 if fields[i][0] in "RC" else 1
        out.update(fields[i + 1:i + 1 + n])
        i += 1 + n
    return out


def lead_implement(root: Path, conn, run_id: str, task_id: str) -> dict:
    """Headless lead step: the role's adapter edits the worktree (real leads never commit), then the
    runtime checks the scope of the actual Git changes and commits them under its own identity."""
    run = store.get_run(conn, run_id)
    plan = plan_of(conn, root, run)
    task = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
    if task is not None:  # before the worktree, packet or any transition (unknown task: start_task says so)
        _check_roles(conn, root, run, [f"{task['owner']}_lead"])
    st = start_task(root, conn, run_id, task_id)
    if st["state"] != "implementing":
        raise MaestroError(f"lead can implement only while implementing (state {st['state']})",
                           code="invalid_state")
    run = store.get_run(conn, run_id)
    prompt = prompts.lead(packets.load_packet(conn, root, run_id, st["packet_id"]), task,
                          _previous_findings(conn, root, run, task_id))
    job_id = f"lead-{task_id}-{uuid.uuid4().hex[:8]}"
    cfg, wt = role_cfg(conn, root, run, st["role"]), Path(st["worktree"])
    name = _adapter_name(conn, root, run, st["role"])
    try:
        inv_id, attempt_id, n = _start_invocation(conn, run_id, job_id, "implement", st["role"], name,
                                                  real_cap(conn, root, run_id))
    except MaestroError as e:
        if e.code != "real_call_cap":
            raise
        with store.tx(conn):
            if store.get_run(conn, run_id)["state"] == "implementing":
                store.apply_transition(conn, run_id, "decision_required", {"reason": "real_call_cap", **e.details})
        raise MaestroError(str(e), code="real_call_cap", next_command=next_command(conn, run_id),
                           **e.details) from None
    res = _invoke(root, name, cfg, "implement", n, job_id, attempt_id, wt,
                  lambda a: a.implement(wt, Path(st["packet_dir"]), cfg, prompt=prompt,
                                        out_dir=_run_dir(root, run_id) / "lead" / task_id / "attempts",
                                        job_id=job_id, budget=_budget(root), attempt_id=attempt_id))
    with store.tx(conn):
        _finish_invocation(conn, inv_id, res)
        store.append_event(conn, run_id, "lead_invocation", {"job_id": job_id, "role": st["role"], "ok": res.ok,
                                                             "failure": res.failure})
    if not res.ok:
        raise MaestroError(f"lead implementation failed: {res.failure}", code="implement_failed",
                           failure=res.failure, detail=res.failure_detail)
    check = workspace.scope_check(root, task_id, run["base_sha"], task["owned_paths"], worktree=wt)
    if check["violations"]:  # nothing is committed; the worktree is left for the lead to fix
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_scope_violation",
                               {"job_id": job_id, "paths": sorted({v["path"] for v in check["violations"]})})
        raise MaestroError("the lead changed files outside its owned paths", code="scope_violation",
                           violations=check["violations"])
    approved = sorted({c["path"] for c in check["uncommitted"]})
    if not approved:
        # a lead call that changed nothing must not buy another review of the same code
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_no_changes", {"job_id": job_id, "role": st["role"]})
            if store.get_run(conn, run_id)["state"] == "implementing":
                store.apply_transition(conn, run_id, "decision_required",
                                       {"reason": "lead_no_changes", "job_id": job_id})
        raise MaestroError("the lead call changed no files; nothing new to review", code="lead_no_changes",
                           job_id=job_id, next_command=next_command(conn, run_id))
    _stage(wt, approved)  # exactly the paths the scope check saw, never `add -A .`
    staged = _staged_paths(wt)
    stray = sorted(p for p in staged if p not in approved or not workspace.in_scope(p, task["owned_paths"]))
    if stray or not staged:
        git(wt, "reset", "-q")  # unstage; the worktree files are left as they are
        with store.tx(conn):
            store.append_event(conn, run_id, "lead_scope_violation", {"job_id": job_id, "paths": stray,
                                                                      "reason": "staged index mismatch"})
        raise MaestroError("staged changes differ from the scope-checked changes; nothing committed",
                           code="scope_violation", staged=sorted(staged), approved=approved, stray=stray)
    proc = subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"maestro: {task_id} lead changes"],
                          capture_output=True, text=True, env={**os.environ, **RUNTIME_AUTHOR})
    if proc.returncode != 0:
        raise MaestroError(f"runtime commit failed: {proc.stderr.strip()}", code="git_error")
    check = workspace.scope_check(root, task_id, run["base_sha"], task["owned_paths"], worktree=wt)
    if not check["ok"]:
        raise MaestroError("worktree not clean and in scope after the runtime commit", code="scope_violation",
                           violations=check["violations"], uncommitted=check["uncommitted"])
    return {**st, "job_id": job_id, "call": n, "commit": check["candidate_sha"],
            "usage": res.usage, "usage_reason": res.usage_reason}
