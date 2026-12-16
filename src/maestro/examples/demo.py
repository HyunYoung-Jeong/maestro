"""`flow demo --fake`: the whole A (claude_lead) or B (codex_lead) loop on a generated example repo,
with fake adapters only (no auth, no tmux, no network, no model calls).

new -> attach-request -> submit -> lead implements (fake, commits) -> review round 1 returns F-01
(blocking) -> respond fixed -> lead fixes -> review round 2 returns [] -> respond [] -> done.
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

from .. import MaestroError, reviews, store
from ..spec import SINGLE_LEAD_MODES


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _wait_done(p, run_id: str, job_id: str, timeout_s: float = 120) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        out = reviews.wait(p.root, p.conn, run_id, job_id)
        if out["state"] == "done":
            return out
    raise MaestroError(f"demo review job {job_id} did not finish", code="demo_timeout")


def demo(execution: str = "claude_lead", directory: str | None = None) -> dict:
    from ..cli import Project, new, submit  # late: cli imports this module lazily

    data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
    lead = SINGLE_LEAD_MODES[execution]
    reviewer = "codex" if lead == "claude" else "claude"
    root = Path(directory or tempfile.mkdtemp(prefix="maestro-demo-")).resolve()
    if root.exists() and any(root.iterdir()):
        raise MaestroError(f"{root} is not empty", code="demo_dir_not_empty")
    for k, v in (("NAME", "maestro-demo"), ("EMAIL", "demo@example.invalid")):
        for who in ("AUTHOR", "COMMITTER"):
            os.environ.setdefault(f"GIT_{who}_{k}", v)

    scenario = {f"{lead}_lead#{i + 1}": {"write": w} for i, w in enumerate(data["lead_writes"])}
    scenario |= {f"{reviewer}_reviewer#{i + 1}": {"findings": f} for i, f in enumerate(data["review_findings"])}
    unit = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
    project = {**data["files"],
               "orchestration/fake-scenario.json": json.dumps(scenario, indent=2) + "\n",
               "orchestration/config.toml":
                   f'[checks.unit]\ncommand = {json.dumps(unit)}\n\n'
                   '[adapters]\nmode = "fake"\nscenario = "orchestration/fake-scenario.json"\n\n'
                   '[review]\nwait_seconds = 5\n'}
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

    rounds = []
    for i, _ in enumerate(data["review_findings"]):
        reviews.lead_implement(root, p.conn, run_id, "T-1")
        req = reviews.request_review(root, p.conn, run_id)
        if req["state"] != "reviewing":
            raise MaestroError(f"demo round {i + 1}: review not started ({req['state']})", code="demo_failed",
                               detail=req)
        _wait_done(p, run_id, req["job_id"])
        j = reviews.job(p.conn, run_id, req["job_id"])
        findings = reviews._findings(p.conn, root, j)
        responses = [{"finding_id": f["id"], "status": "fixed", "note": "fixed in the next candidate"}
                     for f in findings]
        resp = reviews.respond(root, p.conn, run_id, {"job_id": j["job_id"], "scope_id": j["scope_id"],
                                                      "candidate_id": j["candidate_id"], "responses": responses})
        rounds.append({"round": j["round"], "job_id": j["job_id"], "candidate_sha": req["candidate_sha"],
                       "findings": [f["id"] for f in findings], "after_respond": resp["state"]})

    run = store.get_run(p.conn, run_id)
    states = [r[0] for r in p.conn.execute(
        "SELECT to_state FROM events WHERE run_id=? AND to_state IS NOT NULL ORDER BY seq", (run_id,))]
    cands = [r["candidate_sha"] for r in p.conn.execute(
        "SELECT candidate_sha FROM candidates WHERE run_id=? ORDER BY rowid", (run_id,))]
    final = reviews.latest_candidate(p.conn, run_id, run["plan_version"], "T-1")
    calls = {f"{r['role']}.{r['method']}": r["n"] for r in p.conn.execute(
        "SELECT role, method, COUNT(*) AS n FROM invocations WHERE run_id=? GROUP BY role, method ORDER BY role",
        (run_id,))}
    return {"demo_dir": str(root), "run_id": run_id, "execution": execution, "lead": f"{lead}_lead",
            "reviewer": f"{reviewer}_reviewer", "final_state": run["state"], "states_visited": states,
            "rounds": rounds, "candidate_shas": cands, "reviewed_sha": rounds[-1]["candidate_sha"],
            "final_sha": final["candidate_sha"],
            "reviewed_sha_equals_final": rounds[-1]["candidate_sha"] == final["candidate_sha"],
            "invocations": calls}
