"""`flow demo --fake|--real`: the whole A (claude_lead), B (codex_lead) or C (parallel) loop on a
generated example repo with a known regression (mean([]) must return 0.0).

--fake: fake adapters only (no auth, no tmux, no network, no model calls). Round 1 returns F-01
(blocking), the lead fixes it, round 2 returns [] -> done.
--execution parallel (mode C): Claude builds mean() (T-1) and Codex builds shout() (T-2) in their own
worktrees, each `ready`s its candidate, Claude's integration merges them, and each lead reviews the
other's scope. Round 1 finds F-01 in T-1 only; round 2 re-runs only T-1 and reuses T-2's ready
record (one codex_lead call in total).
--real (A, B or C): the real CLIs with the demo's low-effort models config (ADR-0006), a per-run
real-call cap and a per-call Claude budget. Real reviewers run under the OS isolation of ADR-0008 in
every mode. A real reviewer may find nothing in round 1 ("done after round 1"). Every finding is
answered "fixed" and the lead gets it in its next prompt. When the cap or the review rounds run out
the run is left in needs_decision and the summary says so.

The loop itself is `drive.drive` (`flow drive`); this module builds the project and the run, then
summarises.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

from .. import MaestroError, drive, reviews, store
from ..spec import SINGLE_LEAD_MODES


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _config(unit: list[str], real: dict | None) -> str:
    out = f'[checks.unit]\ncommand = {json.dumps(unit)}\n\n'
    if real is None:
        return out + ('[adapters]\nmode = "fake"\nscenario = "orchestration/fake-scenario.json"\n\n'
                      '[review]\nwait_seconds = 5\n')
    return out + ('[adapters]\nmode = "real"\n\n[review]\n'
                  + "".join(f"{k} = {json.dumps(v)}\n" for k, v in real.items()))


def prepare(execution: str = "claude_lead", directory: str | None = None, real: bool = False,
            controller: str = "headless"):
    """Build the demo project and a submitted run. Returns (Project, run_id). `controller`:
    "interactive" runs the leads in the real apps in the studio's panes (ADR-0014)."""
    from ..cli import Project, new, submit  # late: cli imports this module lazily

    data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
    parallel = execution == "parallel"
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
    plan = sub(data["plan"])
    for task in plan["tasks"]:
        task["controller"] = controller
    (inputs / "plan.json").write_text(json.dumps(plan), "utf-8")
    submit(p, run_id, str(inputs / "brief.json"), str(inputs / "plan.json"))
    return p, run_id


def demo(execution: str = "claude_lead", directory: str | None = None, real: bool = False,
         interactive: bool = False, socket: str | None = None) -> dict:
    if interactive and not real:
        raise MaestroError("`demo --interactive` needs --real: fake adapters have no app to show",
                           code="fake_required")
    p, run_id = prepare(execution, directory, real, "interactive" if interactive else "headless")
    if interactive:  # the studio the leads run in; watch it with the printed attach command
        from ..terminal import studio
        opened = studio(p.root, socket=socket, attach=False)
        print(json.dumps({"studio": " ".join(f"'{a}'" if a.startswith("=") else a for a in opened["attach"]), "run_id": run_id}), file=sys.stderr, flush=True)
    root, parallel = p.root, execution == "parallel"
    driven = drive.drive(root, p.conn, run_id)
    rounds = driven["rounds"]
    outcome = driven["outcome"]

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
    else:
        lead = SINGLE_LEAD_MODES[execution]
        reviewer = "codex" if lead == "claude" else "claude"
    costs = [c["cost_usd"] for c in per_call if isinstance(c["cost_usd"], (int, float))]
    # e.g. Codex reports no cost: a partial value covers only the calls that reported one
    total = {"value": round(sum(costs), 4) if costs else None, "reported_calls": len(costs),
             "total_calls": len(per_call), "partial": bool(costs) and len(costs) < len(per_call)}
    if not costs:
        total["reason"] = "no call reported a cost" if per_call else "no model call was made"
    return {"demo_dir": str(root), "run_id": run_id, "execution": execution,
            "mode": reviews.run_mode(p.conn, root, run), "requested_mode": "real" if real else "fake",
            "lead": f"{lead}_lead", "reviewer": f"{reviewer}_reviewer", "final_state": run["state"],
            "outcome": outcome, "next_command": reviews.next_command(p.conn, run_id),
            "finding_policy": driven["policy"], "metrics": driven["metrics"],
            "states_visited": states, "rounds": rounds, "candidate_shas": cands, "reviewed_sha": reviewed,
            "final_sha": final_sha, "reviewed_sha_equals_final": reviewed is not None and reviewed == final_sha,
            "invocations": calls, "invocation_details": per_call,
            "total_cost_usd": total}
