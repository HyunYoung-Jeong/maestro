"""Shared helpers for the v0.4.5-review acceptance tests (R01-R15, integration A/B/C): temporary Git
projects, fake adapters at the model boundary, real runtime functions and CLI for every transition."""

import json
import sys
from pathlib import Path

from maestro import drive as drive_mod, questions, store

PASS = [sys.executable, "-c", "pass"]
LEADS = {"claude_lead": ("claude", "codex"), "codex_lead": ("codex", "claude")}


def configure(repo, scenario, *, check=PASS, extra_checks="", extra_config=""):
    repo.write("orchestration/config.toml",
               "[checks.resume_same_job]\n" + (f"command = {json.dumps(check)}\n" if check else "") + extra_checks +
               '\n[adapters]\nmode = "fake"\nscenario = "orchestration/scenario.json"\n'
               "\n[review]\nwait_seconds = 0.3\n" + extra_config)
    repo.write("orchestration/scenario.json", json.dumps(scenario))
    repo.commit("orchestration/config.toml", "orchestration/scenario.json", msg="fake config")


def single(repo, scenario, *, mode="claude_lead", check=PASS, topic="resume", request=b"Resume the run after a crash.\n",
           brief_changes=None, plan_changes=None, before_submit=None, slots=None, budget=None, docs=None,
           deliverable=None, extra_checks="", extra_config=""):
    """A submitted single-lead run (fixtures brief-v2 / plan-v3-claude-lead). Returns (run_id, conn)."""
    if docs:
        for rel, text in docs.items():
            repo.write(rel, text)
        repo.commit(*docs, msg="docs")
    configure(repo, scenario, check=check, extra_checks=extra_checks, extra_config=extra_config)
    lead, rev = LEADS[mode]
    run_id = repo.flow("new", "--topic", topic)["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=request)
    if before_submit:
        before_submit(run_id)
    brief = repo.json_file("brief-v2.json", run_id=run_id, **(brief_changes or {}))
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, mode=mode)
    plan["tasks"][0].update(owner=lead, reviewer=rev, **({"deliverable": deliverable} if deliverable else {}))
    plan["integration"]["owner"] = lead
    plan["review_slots"] = slots or [{**plan["review_slots"][0], "reviewer": rev}]
    if budget:
        plan["budget"] = budget
    plan.update(plan_changes or {})
    out = repo.flow("submit", run_id, "--brief", repo.save("brief.json", brief), "--plan", repo.save("plan.json", plan))
    assert out["ok"], out
    return run_id, store.connect(repo.root / ".maestro")


def drive(repo, run_id, **kw):
    return drive_mod.drive(repo.root, store.connect(repo.root / ".maestro"), run_id, **kw)


def calls(conn, run_id, role=None, method=None):
    sql, args = "SELECT COUNT(*) FROM invocations WHERE run_id=?", [run_id]
    if role:
        sql, args = sql + " AND role=?", args + [role]
    if method:
        sql, args = sql + " AND method=?", args + [method]
    return conn.execute(sql, args).fetchone()[0]


def prompts(repo, run_id, task="T-1"):
    """Every prompt the fake lead received for `task`, oldest first (attempt dirs by creation time)."""
    d = repo.root / ".maestro" / "runs" / run_id / "lead" / task / "attempts"
    return [p.read_text("utf-8") for p in sorted(d.glob("*/prompt.txt"), key=lambda p: p.stat().st_mtime_ns)]


def state(conn, run_id):
    return store.get_run(conn, run_id)["state"]


def answer(repo, conn, run_id, qid, ans, source="terminal", key=None):
    return questions.apply_answer(repo.root, conn, run_id, qid, ans, source=source,
                                  answer_key=key or f"test:{qid}:{json.dumps(ans, sort_keys=True)}", evidence={})


def ask(repo, conn, run_id, text, tasks=("T-1",), issue=None, options=None):
    return questions.ask(repo.root, conn, run_id, {
        "asker": "claude_lead", "issue": issue or text[:40], "text": text,
        "blocked_tasks": [{"task_id": t} for t in tasks], **({"options": options} if options else {})})


def file_at(repo, run_id, task, rel):
    """`rel` as the task's latest candidate commit holds it (None if absent): what was submitted."""
    import subprocess
    sha = final_sha(store.connect(repo.root / ".maestro"), run_id, task)
    out = subprocess.run(["git", "-C", str(repo.root), "show", f"{sha}:{rel}"], capture_output=True)
    return out.stdout.decode("utf-8") if out.returncode == 0 else None


def final_sha(conn, run_id, task):
    return conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND task_id=? ORDER BY seq DESC LIMIT 1",
                        (run_id, task)).fetchone()[0]


def events(conn, run_id, type_):
    return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE run_id=? AND type=? ORDER BY seq",
                                                   (run_id, type_))]


ROOT = Path(__file__).parent
