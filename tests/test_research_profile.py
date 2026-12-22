"""T1 (ADR-0023): the maestro-template research profile applied to a fresh template copy runs a fake
analysis task to `done` on this runtime: blind + independent reviews with the focus lines, the `analysis`
check's metrics.json and figure, the ledger in the next run's context. Skipped without a template checkout
that has profiles/research (MAESTRO_TEMPLATE_DIR). Fake adapters; real apply script, Git, checks, drive."""

import json
import shutil
import subprocess
import sys

import pytest

from maestro import drive as drive_mod, store
from maestro.cli import main

from test_p9_template import TEMPLATE

PROFILE = TEMPLATE / "profiles" / "research"
pytestmark = pytest.mark.skipif(not (PROFILE / "apply.py").is_file(),
                                reason=f"SKIPPED: no research profile at {PROFILE} (set MAESTRO_TEMPLATE_DIR)")

EXPERIMENT = '''"""E-001: mean of a fixed canary sample (seed 7)."""
import random


def run(out_dir):
    rng = random.Random(7)
    xs = [rng.gauss(0.0, 1.0) for _ in range(200)]
    (out_dir / "sample.csv").write_text("\\n".join(f"{x:.6f}" for x in xs) + "\\n")
    return {"mean": round(sum(xs) / len(xs), 6), "n": len(xs), "seed": 7}
'''
LEDGER = "# E-001 sample mean\n\nHypothesis: the canary sample mean is near 0. Verdict: see metrics e_001__mean.\n"


def sh(root, *argv):
    return subprocess.run(argv, cwd=root, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    root = tmp_path / "study"
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro", "__pycache__"))
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    assert "research profile applied" in sh(root, sys.executable, "profiles/research/apply.py")
    again = subprocess.run([sys.executable, "profiles/research/apply.py"], cwd=root, capture_output=True, text=True)
    assert again.returncode != 0 and "already applied" in again.stderr
    (root / "scenario.json").write_text(json.dumps({"claude_lead": {"write": {
        "experiments/e_001.py": EXPERIMENT, "docs/experiments/E-001-sample-mean.md": LEDGER}}}))
    monkeypatch.setenv("MAESTRO_FAKE_SCENARIO", str(root / "scenario.json"))
    # the check runs `python3 experiments/run.py`: make python3 this interpreter
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{bindir}:{__import__('os').environ['PATH']}")
    sh(root, "git", "init", "-q", "-b", "main")
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-q", "-m", "template + research profile")
    monkeypatch.chdir(root)

    def flow(*args):
        capsys.readouterr()
        code = main([str(a) for a in args])
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["ok"], out
        return out
    return root, flow


def submit(root, flow, tmp_path, request):
    run_id = flow("new", "--topic", "sample-mean")["run_id"]
    (tmp_path / "request.md").write_text(request)
    flow("attach-request", run_id, "--file", tmp_path / "request.md")
    ex = root / "orchestration" / "examples"
    brief = json.loads((ex / "brief.json").read_text().replace("REPLACE_WITH_RUN_ID", run_id))
    brief.update(goal="estimate the mean of the fixed canary sample", constraints=[
        "procedure fixed in advance: 200 draws of N(0,1) with seed 7; report the sample mean"],
        acceptance=[{"id": "AC-1", "basis": [], "given": "the fixed canary sample", "when": "the analysis check runs",
                     "then": "metrics.json reports e_001__mean, n and seed"}])
    plan = json.loads((ex / "plan.json").read_text().replace("REPLACE_WITH_RUN_ID", run_id))
    plan["tasks"][0].update(owned_paths=["experiments/e_001.py", "docs/experiments/E-001-sample-mean.md"],
                            deliverable="experiment E-001 and its ledger entry")
    plan["integration"]["checks"] = ["analysis"]
    plan["review_slots"] = [
        {"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
         "required": True, "phases": ["initial"]},
        {"slot_id": "R-2", "scope_id": "T-1", "reviewer": "codex", "mode": "blind", "level": "L0",
         "required": True, "phases": ["initial"]}]
    plan["budget"] = {"max_review_rounds": 2, "max_review_calls": 4}
    for name, doc in (("brief", brief), ("plan", plan)):
        (tmp_path / f"{name}.json").write_text(json.dumps(doc))
    flow("submit", run_id, "--brief", tmp_path / "brief.json", "--plan", tmp_path / "plan.json")
    return run_id


def test_research_profile_runs_an_analysis_task_to_done(project, tmp_path):
    root, flow = project
    run_id = submit(root, flow, tmp_path, "Estimate the mean of the fixed canary sample.\n")
    conn = store.connect(root / ".maestro")
    out = drive_mod.drive(root, conn, run_id)
    assert out["state"] == "done", out
    run_dir = root / ".maestro" / "runs" / run_id
    (check,) = json.loads(conn.execute("SELECT results FROM validations WHERE run_id=? AND passed=1",
                                       (run_id,)).fetchone()[0])
    m = check["metrics"]
    assert check["check"] == "analysis" and m["e_001__n"] == 200 and m["e_001__seed"] == 7
    assert abs(m["e_001__mean"]) < 0.3 and m["env_python"] and "env_platform" in m
    assert {o["path"] for o in check["outputs"]} == {"metrics.json", "e_001/sample.csv"}
    # two review jobs (independent + blind), both told the analysis focus
    jobs = conn.execute("SELECT review_slot_id FROM review_jobs WHERE run_id=? ORDER BY 1", (run_id,)).fetchall()
    assert [j[0] for j in jobs] == ["R-1", "R-2"]
    prompts = [p.read_text() for p in (run_dir / "reviews").rglob("prompt.txt")]
    assert len(prompts) == 2 and all("Data leakage" in p and "metrics.json" in p for p in prompts)
    assert "e_001__mean" in (run_dir / "result.md").read_text()

    # the next run on a base that holds the ledger gets it in its context bundle
    sh(root, "git", "merge", "-q", f"maestro/{run_id}/T-1")
    nxt = flow("new", "--topic", "follow-up")["run_id"]
    bundle = json.loads((root / ".maestro" / "runs" / nxt / "context-v1.json").read_text())
    assert {d["path"] for d in bundle["documents"]} == {"docs/experiments/README.md",
                                                       "docs/experiments/E-001-sample-mean.md"}
