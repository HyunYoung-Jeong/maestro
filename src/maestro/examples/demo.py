"""`flow demo --fake|--real`: the whole A (claude_lead) or B (codex_lead) loop on a generated example
repo with a known regression (mean([]) must return 0.0).

--fake: fake adapters only (no auth, no tmux, no network, no model calls). Round 1 returns F-01
(blocking), the lead fixes it, round 2 returns [] -> done.
--execution parallel (mode C, fake only): Claude builds mean() (T-1) and Codex builds shout() (T-2) in
their own worktrees, each `ready`s its candidate, Claude's integration merges them, and each lead
reviews the other's scope. Round 1 finds F-01 in T-1 only; round 2 re-runs only T-1 and reuses T-2's
ready record (one codex_lead call in total).
--real: the real CLIs with the demo's low-effort models config (ADR-0006), a per-run real-call cap and
a per-call Claude budget. A real reviewer may find nothing in round 1 ("done after round 1"). Every
finding is answered "fixed" and the lead gets it in its next prompt. When the cap or the review
rounds run out the run is left in needs_decision and the summary says so.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from importlib.resources import files
from pathlib import Path

from .. import MaestroError, integration, reviews, store
from ..spec import SINGLE_LEAD_MODES


MAX_DEMO_ROUNDS = 10  # mode C demo loop bound (the run budget stops it far earlier)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _wait_done(p, run_id: str, job_id: str, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        out = reviews.wait(p.root, p.conn, run_id, job_id)
        if out["state"] == "done":
            return out
    raise MaestroError(f"demo review job {job_id} did not finish", code="demo_timeout")


def _config(unit: list[str], real: dict | None) -> str:
    out = f'[checks.unit]\ncommand = {json.dumps(unit)}\n\n'
    if real is None:
        return out + ('[adapters]\nmode = "fake"\nscenario = "orchestration/fake-scenario.json"\n\n'
                      '[review]\nwait_seconds = 5\n')
    return out + ('[adapters]\nmode = "real"\n\n[review]\n'
                  + "".join(f"{k} = {json.dumps(v)}\n" for k, v in real.items()))


def _parallel_loop(p, root: Path, run_id: str, wait_s: float) -> tuple[list, dict]:
    """Mode C: implement the tasks that need it, ready both, integrate + cross review, respond."""
    rounds, todo = [], ["T-1", "T-2"]
    for _ in range(MAX_DEMO_ROUNDS):
        try:
            for t in todo:
                reviews.lead_implement(root, p.conn, run_id, t)
            ready = {t: integration.ready(root, p.conn, run_id, t) for t in ("T-1", "T-2")}
            req = reviews.request_review(root, p.conn, run_id)
            if req["state"] != "reviewing":
                return rounds, {"stopped": "review_not_started", "state": req["state"], "reason": req.get("reason")}
            for j in req["jobs"]:
                _wait_done(p, run_id, j["job_id"], wait_s)
        except MaestroError as e:
            return rounds, {"stopped": e.code, "message": str(e),
                            **{k: v for k, v in e.details.items() if k in ("failure", "next_command", "tasks")}}
        jobs, resp, found = reviews.round_jobs(p.conn, run_id, 1), None, []
        for j in jobs:
            findings = reviews._findings(p.conn, root, j)
            found += [{"scope_id": j["scope_id"], **{k: f[k] for k in ("id", "severity", "location")}} for f in findings]
            resp = reviews.respond(root, p.conn, run_id, {
                "job_id": j["job_id"], "scope_id": j["scope_id"], "candidate_id": j["candidate_id"],
                "responses": [{"finding_id": f["id"], "status": "fixed"} for f in findings]})
        rounds.append({"round": jobs[0]["round"], "candidate_sha": req["candidate_sha"], "findings": found,
                       "jobs": [{k: j[k] for k in ("job_id", "scope_id", "reviewer")} for j in jobs],
                       "ready_reused": {t: r["reused"] for t, r in ready.items()}, "after_respond": resp["state"]})
        if resp["state"] != "implementing":
            return rounds, {"stopped": resp["state"]}
        todo = sorted({f["scope_id"] for f in found}) or ["T-1", "T-2"]
    return rounds, {"stopped": "demo_round_limit", "rounds": MAX_DEMO_ROUNDS}


def demo(execution: str = "claude_lead", directory: str | None = None, real: bool = False) -> dict:
    from ..cli import Project, new, submit  # late: cli imports this module lazily

    data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
    parallel = execution == "parallel"
    if parallel and real:
        raise MaestroError("a real mode C demo is not available (its first real run is planned for P9)",
                           code="not_supported")
    if parallel:  # one demo project, two tasks: mean() (Claude) and shout() (Codex)
        par = data["parallel"]
        data = {**data, "request": par["request"], "files": {**data["files"], **par["files"]}, "plan": par["plan"],
                "brief": {**data["brief"], "acceptance": data["brief"]["acceptance"] + par["acceptance"]}}
    lead = "claude" if parallel else SINGLE_LEAD_MODES[execution]
    reviewer = "codex" if lead == "claude" else "claude"
    root = Path(directory or tempfile.mkdtemp(prefix="maestro-demo-")).resolve()
    if root.exists() and any(root.iterdir()):
        raise MaestroError(f"{root} is not empty", code="demo_dir_not_empty")
    for k, v in (("NAME", "maestro-demo"), ("EMAIL", "demo@example.invalid")):
        for who in ("AUTHOR", "COMMITTER"):
            os.environ.setdefault(f"GIT_{who}_{k}", v)

    scenario = {f"{lead}_lead#{i + 1}": {"write": w} for i, w in enumerate(data["lead_writes"])}
    scenario |= {f"{reviewer}_reviewer#{i + 1}": {"findings": f} for i, f in enumerate(data["review_findings"])}
    if parallel:
        scenario |= {f"codex_lead#{i + 1}": {"write": w} for i, w in enumerate(par["t2_writes"])}
    unit = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
    project = {**data["files"], "orchestration/config.toml": _config(unit, data["config_real"] if real else None)}
    if real:
        project["orchestration/models.yaml"] = data["models_real"]
    else:
        project["orchestration/fake-scenario.json"] = json.dumps(scenario, indent=2) + "\n"
    for rel, text in project.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, "utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "demo project")

    p = Project(root)
    run_id = new(p, "demo", data["request"].encode("utf-8"))["run_id"]
    fill = {"RUN": run_id, "MODE": execution, "LEAD": lead, "REVIEWER": reviewer}
    sub = lambda doc: json.loads(json.dumps(doc), object_hook=lambda d: {
        k: (fill.get(v, v) if isinstance(v, str) else v) for k, v in d.items()})
    inputs = p.state_dir / "demo-inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    (inputs / "brief.json").write_text(json.dumps(sub(data["brief"])), "utf-8")
    (inputs / "plan.json").write_text(json.dumps(sub(data["plan"])), "utf-8")
    submit(p, run_id, str(inputs / "brief.json"), str(inputs / "plan.json"))

    rounds, outcome = [], None
    wait_s = 2 * (data["config_real"]["timeout_seconds"] if real else 60) + 60
    if parallel:
        rounds, outcome = _parallel_loop(p, root, run_id, wait_s)
    while outcome is None:
        try:
            reviews.lead_implement(root, p.conn, run_id, "T-1")
            req = reviews.request_review(root, p.conn, run_id)
            if req["state"] != "reviewing":
                outcome = {"stopped": "review_not_started", "state": req["state"], "reason": req.get("reason")}
                break
            _wait_done(p, run_id, req["job_id"], wait_s)
        except MaestroError as e:
            outcome = {"stopped": e.code, "message": str(e), **{k: v for k, v in e.details.items()
                                                               if k in ("failure", "next_command", "used", "cap")}}
            break
        j = reviews.job(p.conn, run_id, req["job_id"])
        findings = reviews._findings(p.conn, root, j)
        responses = [{"finding_id": f["id"], "status": "fixed", "note": "fixed in the next candidate"}
                     for f in findings]
        resp = reviews.respond(root, p.conn, run_id, {"job_id": j["job_id"], "scope_id": j["scope_id"],
                                                      "candidate_id": j["candidate_id"], "responses": responses})
        rounds.append({"round": j["round"], "job_id": j["job_id"], "candidate_sha": req["candidate_sha"],
                       "findings": [{k: f[k] for k in ("id", "severity", "location")} for f in findings],
                       "after_respond": resp["state"]})
        if resp["state"] != "implementing":
            outcome = {"stopped": resp["state"]}

    run = store.get_run(p.conn, run_id)
    states = [r[0] for r in p.conn.execute(
        "SELECT to_state FROM events WHERE run_id=? AND to_state IS NOT NULL ORDER BY seq", (run_id,))]
    cands = [r["candidate_sha"] for r in p.conn.execute(
        "SELECT candidate_sha FROM candidates WHERE run_id=? ORDER BY seq", (run_id,))]
    final = reviews.latest_candidate(p.conn, run_id, run["plan_version"], "integration" if parallel else "T-1")
    calls, per_call = {}, []
    for r in p.conn.execute("SELECT * FROM invocations WHERE run_id=? ORDER BY id", (run_id,)):
        key = f"{r['role']}.{r['method']}"
        calls[key] = calls.get(key, 0) + 1
        res = json.loads(r["result"]) if r["result"] else {}
        usage = res.get("usage") or {}
        per_call.append({"role": r["role"], "method": r["method"], "adapter": r["adapter"],
                         "ok": None if r["ok"] is None else bool(r["ok"]), "failure": res.get("failure"),
                         "requested_model": res.get("requested_model"), "observed_model": res.get("observed_model"),
                         "duration_s": res.get("duration_s"), "tokens": usage.get("tokens"),
                         "cost_usd": usage.get("cost_usd"), "usage_reason": res.get("usage_reason")})
    reviewed = rounds[-1]["candidate_sha"] if rounds else None
    # the final SHA is the branch tip itself, not only the stored candidate record
    tip_task = "integration" if parallel else "T-1"
    tip = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", f"refs/heads/maestro/{run_id}/{tip_task}"],
                         capture_output=True, text=True).stdout.strip() or None
    final_sha = final["candidate_sha"] if final and final["candidate_sha"] == tip else None
    if parallel:
        lead, reviewer = "claude+codex", "codex+claude"
    return {"demo_dir": str(root), "run_id": run_id, "mode": "real" if real else "fake", "execution": execution,
            "lead": f"{lead}_lead", "reviewer": f"{reviewer}_reviewer", "final_state": run["state"],
            "outcome": outcome, "next_command": reviews.next_command(p.conn, run_id),
            "states_visited": states, "rounds": rounds, "candidate_shas": cands, "reviewed_sha": reviewed,
            "final_sha": final_sha, "reviewed_sha_equals_final": reviewed is not None and reviewed == final_sha,
            "invocations": calls, "invocation_details": per_call,
            "total_cost_usd": round(sum(c["cost_usd"] or 0 for c in per_call), 4)}
