"""v0.4.5 review acceptance P1-2: both leads delegate to runtime-managed workers; the runtime records,
scopes, runs, checks and merges them, and keeps a research worker's notes. Fake adapters only."""

import json

import pytest

from acceptance import calls, drive, events, single
from test_review_loop import V2

HELPER = "def helper():\n    return 'continue'\n"


@pytest.mark.parametrize("mode", ["claude_lead", "codex_lead"])
def test_lead_delegates_a_write_and_a_research_worker(repo, mode):
    lead = mode.split("_")[0]
    request = {"workers": [{"id": "W-1", "kind": "write", "owned_paths": ["src/helper.py"], "prompt": "add helper()"},
                           {"id": "W-2", "kind": "research", "prompt": "how is resume tested? write notes.md"}]}
    scenario = {f"{mode}#1": {"write": {"src/resume.py": V2, "maestro-delegate.json": json.dumps(request)}},
                f"{lead}_worker#1": {"write": {"src/helper.py": HELPER}},
                f"{lead}_research#1": {"write": {"notes.md": "resume is tested by tests/test_resume.py\n",
                                                 "src/resume.py": "scratch edits are discarded\n"}}}
    run_id, conn = single(repo, scenario, mode=mode, plan_changes=None)
    out = drive(repo, run_id)
    assert out["state"] == "done", out
    assert calls(conn, run_id, mode) == 1 and calls(conn, run_id, f"{lead}_worker") == 1
    assert calls(conn, run_id, f"{lead}_research") == 1
    rows = conn.execute("SELECT task_id, parent_task_id, lead, workspace FROM delegations WHERE run_id=? ORDER BY task_id",
                        (run_id,)).fetchall()
    assert [(r[0], r[1], r[2], bool(r[3])) for r in rows] == [("W-1", "T-1", lead, True), ("W-2", "T-1", lead, False)]
    wc = conn.execute("SELECT ok FROM worker_checks WHERE run_id=? AND task_id='W-1'", (run_id,)).fetchall()
    assert [r[0] for r in wc] == [1]
    fin = {e["id"]: e for e in events(conn, run_id, "worker_finished")}
    assert fin["W-1"]["merged"] is True and fin["W-2"]["notes"] == "workers/W-2/notes.md"
    cand = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()[0]
    from conftest import git
    tree = git(repo.root, "ls-tree", "-r", "--name-only", cand).split()
    assert "src/helper.py" in tree and "maestro-delegate.json" not in tree and "notes.md" not in tree
    assert git(repo.root, "show", f"{cand}:src/resume.py") == V2       # the research worker changed nothing
    assert (repo.root / ".maestro" / "runs" / run_id / "workers" / "W-2" / "notes.md").read_text().startswith("resume")
    assert not (repo.root / ".maestro" / "worktrees" / run_id / "W-2-research").exists()


def test_a_worker_outside_the_parent_scope_is_refused(repo):
    request = {"workers": [{"id": "W-1", "kind": "write", "owned_paths": ["docs/x.md"], "prompt": "edit docs"}]}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2,
                                                             "maestro-delegate.json": json.dumps(request)}}})
    out = drive(repo, run_id)
    assert out["outcome"]["stopped"] == "invalid_delegation" and calls(conn, run_id, "claude_worker") == 0
