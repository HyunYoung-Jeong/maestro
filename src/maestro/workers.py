"""Runtime-managed workers (P1-2, ADR-0018 D7): a lead hands bounded sub-tasks to worker CLIs.

A lead (Claude or Codex) asks for workers by writing `maestro-delegate.json` in its worktree during its
implement call:

    {"workers": [{"id": "W-1", "kind": "write", "owned_paths": ["src/a/util.py"], "prompt": "..."},
                 {"id": "W-2", "kind": "research", "prompt": "..."}]}

After the lead call returns, the runtime removes the request (it is never part of a candidate),
records each worker through `integration.delegate` (scope inside the parent's owned paths), and runs
the worker role (`<lead>_worker` / `<lead>_research` in models.yaml) through the same invocation
bookkeeping as every other call. A write worker edits its own worktree branched from the parent; the
runtime commits it, runs `integration.worker_check`, and merges a passing worker into the parent's
branch (--no-ff, so `check_delegations` can prove every worker commit was checked). A held worker is
never merged. A research worker runs in a throw-away detached worktree; only its `notes.md` is kept
(frozen under the run as `workers/<id>/notes.md`), and its worktree is removed.

Native sub-agents inside a lead CLI (Claude Code's Task tool, Codex's own delegation) stay invisible
to the runtime: they are the lead's business and count as the lead's call. Only these workers are
observed, scoped and checked."""

import json
import shutil
import subprocess
from pathlib import Path

from . import MaestroError, integration, packets, reviews, store, workspace

REQUEST = "maestro-delegate.json"
MAX_WORKERS = 3


def take_request(wt: Path) -> list[dict]:
    """Read and remove the lead's request; a malformed one is refused (and still removed)."""
    path = wt / REQUEST
    if not path.is_file():
        return []
    raw = path.read_text("utf-8", "replace")
    path.unlink()
    try:
        workers = json.loads(raw)["workers"]
    except (ValueError, KeyError, TypeError):
        raise MaestroError(f"{REQUEST} must be {{\"workers\": [...]}}", code="invalid_delegation") from None
    if not isinstance(workers, list) or len(workers) > MAX_WORKERS:
        raise MaestroError(f"{REQUEST}: at most {MAX_WORKERS} workers", code="invalid_delegation")
    for w in workers:
        if not isinstance(w, dict) or not isinstance(w.get("id"), str) or w.get("kind") not in ("write", "research") \
                or not isinstance(w.get("prompt"), str) or not w["prompt"].strip():
            raise MaestroError(f"{REQUEST}: each worker needs id, kind write|research and a prompt",
                               code="invalid_delegation")
        if w["kind"] == "write" and not w.get("owned_paths"):
            raise MaestroError(f"{REQUEST}: a write worker needs owned_paths", code="invalid_delegation")
    return workers


def run(root: Path, conn, run, task: dict, st: dict, wt: Path, lead_job: str) -> list[dict]:
    """Run the workers the lead asked for; returns one summary per worker. Called after the lead's
    call succeeded and before its changes are scope-checked."""
    workers = take_request(wt)
    canaries = packets.load_config(root)["canaries"]
    for w in workers:  # a worker prompt goes to a model provider: same secret/canary rule as every packet
        if packets.has_secret(w["prompt"], canaries):
            raise MaestroError(f"{REQUEST}: worker {w['id']} prompt matches a secret pattern or canary; nothing sent",
                               code="packet_blocked")
    out = []
    lead = st["role"].split("_")[0]
    for w in workers:
        role = f"{lead}_{'worker' if w['kind'] == 'write' else 'research'}"
        cfg = reviews.role_cfg(conn, root, run, role)
        rec = integration.delegate(root, conn, run["run_id"], {
            "task_id": w["id"], "parent_task_id": task["task_id"], "lead": lead, "role": role,
            "model": cfg.get("model_id") or "unconfigured", "reason": w["prompt"][:200],
            "inputs": [], "owned_paths": list(w.get("owned_paths") or []) if w["kind"] == "write" else [],
            "allowed_actions": ["edit"] if w["kind"] == "write" else ["read"],
            "expected_output": "commits in owned paths" if w["kind"] == "write" else "notes.md",
            "criteria": list(task["criteria"])})
        cwd = Path(rec["workspace"]) if rec["workspace"] else _scratch(root, run["run_id"], w["id"], wt)
        res, job_id = _call(root, conn, run, role, cfg, cwd, w["prompt"], task["task_id"], st)
        summary = {"id": w["id"], "kind": w["kind"], "role": role, "job_id": job_id, "ok": res.ok}
        if res.ok and w["kind"] == "write":
            summary.update(_land(root, conn, run, w, cwd, wt))
        elif res.ok:
            summary.update(_notes(root, conn, run, w, cwd))
        if not rec["workspace"]:
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(cwd)], capture_output=True)
            shutil.rmtree(cwd, ignore_errors=True)
        with store.tx(conn):
            store.append_event(conn, run["run_id"], "worker_finished", {"lead_job_id": lead_job,
                                                                        "task_id": task["task_id"], **summary})
        out.append(summary)
    return out


def _scratch(root: Path, run_id: str, wid: str, parent: Path) -> Path:
    path = root / ".maestro" / "worktrees" / run_id / f"{wid}-research"
    head = reviews.git(parent, "rev-parse", "HEAD").strip()
    subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "--detach", str(path), head],
                   capture_output=True, check=True)
    return path


def _call(root, conn, run, role, cfg, cwd, prompt, task_id, st):
    import uuid
    job_id = f"worker-{task_id}-{uuid.uuid4().hex[:8]}"
    name = reviews._adapter_name(conn, root, run, role)
    def guard(c):  # inside the reservation's tx: the run is still implementing under the same plan
        now = store.get_run(c, run["run_id"])
        if now["state"] != "implementing" or now["plan_version"] != run["plan_version"]:
            raise MaestroError(f"the run is {now['state']} (plan v{now['plan_version']}); no worker call",
                               code="invalid_state")
    inv_id, attempt_id, n = reviews._start_invocation(conn, run["run_id"], job_id, "implement", role, name,
                                                      reviews.real_cap(conn, root, run["run_id"]), guard=guard)
    res = reviews._invoke(root, name, cfg, "implement", n, job_id, attempt_id, cwd,
                          lambda a: a.implement(cwd, Path(st["packet_dir"]), cfg, prompt=prompt,
                                                out_dir=reviews._run_dir(root, run["run_id"]) / "workers" / "attempts",
                                                job_id=job_id, budget=reviews._budget(root), attempt_id=attempt_id))
    with store.tx(conn):
        reviews._finish_invocation(conn, inv_id, res)
    return res, job_id


def _land(root, conn, run, w, cwd, parent) -> dict:
    """Commit the worker's in-scope changes, check them, merge a passing worker into the parent."""
    row = conn.execute("SELECT worker_base_sha FROM delegations WHERE run_id=? AND task_id=?",
                       (run["run_id"], w["id"])).fetchone()
    check = workspace.scope_check(root, w["id"], row["worker_base_sha"], w["owned_paths"], worktree=cwd)
    approved = sorted({c["path"] for c in check["uncommitted"]})
    if approved and not check["violations"]:
        reviews.commit_exact(cwd, approved, w["owned_paths"], f"maestro: {w['id']} worker changes")
    wc = integration.worker_check(root, conn, run["run_id"], w["id"])
    if wc["held"] or not wc["commits"]:
        return {"merged": False, "held": wc["held"], "violations": [v["path"] for v in wc["violations"]]}
    if store.get_run(conn, run["run_id"])["state"] != "implementing":  # cancelled or parked meanwhile
        return {"merged": False, "held": False, "reason": "run_not_implementing"}
    branch = f"maestro/{run['run_id']}/{w['id']}"
    reviews._git_env(parent, "merge", "--no-ff", "--no-edit", "-m", f"maestro: merge {w['id']}", branch,
                     env=reviews.RUNTIME_AUTHOR)
    return {"merged": True, "held": False, "commits": wc["commits"]}


def _notes(root, conn, run, w, cwd) -> dict:
    notes = cwd / "notes.md"
    if not notes.is_file():
        return {"notes": None}
    rel = f"workers/{w['id']}/notes.md"
    with store.tx(conn):
        sha, _ = store.freeze(conn, run["run_id"], reviews._run_dir(root, run["run_id"]), rel, notes.read_bytes())
    return {"notes": rel, "notes_sha256": sha}
