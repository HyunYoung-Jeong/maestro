"""decisions.py against real git in tmp repos: both §3.1 commit cases, pending, retries."""

import re
from datetime import date

import pytest

from maestro import MaestroError, decisions, store
from maestro.decisions import commit_decision, new_decision_id, render

from conftest import git


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "src.py").write_text("a\n")
    (root / "notes.md").write_text("n\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


def tip(root, ref="main"):
    return git(root, "rev-parse", ref).strip()


def doc(did, text="Keep reviews running after the window closes.", **kw):
    return render(did, "global", text, "user asked", "Slack thread", **kw)


def decision_commits(root, did, ref="main"):
    return git(root, "log", "--format=%H", ref, "--", f"docs/decisions/{did}.md").split()


def test_id_format():
    did = new_decision_id(date(2026, 12, 6))
    assert re.fullmatch(r"D-20261206-[0-9a-f]{32}", did)
    assert new_decision_id() != new_decision_id()


def test_record_issues_once_and_refuses_other_content(tmp_path):
    conn = store.connect(tmp_path / "state")
    conn.executescript(decisions.SCHEMA)
    a = decisions.record(conn, "main", "x", run_id="r1")
    assert decisions.record(conn, "main", "x", run_id="r1") == a          # retry reuses the ID
    assert decisions.record(conn, "other", "x", run_id="r1") != a         # other branch, own ID
    assert decisions.record(conn, "main", "x", run_id="r1", decision_id=a) == a
    with pytest.raises(MaestroError) as e:
        decisions.record(conn, "main", "y", run_id="r1", decision_id=a)
    assert e.value.code == "decision_conflict"
    decisions.mark(conn, a, {"status": "decision_pending", "reason": "operation_in_progress"})
    assert decisions.get(conn, a)["status"] == "decision_pending"
    b = decisions.record(conn, "main", doc(new_decision_id(), supersedes=a), run_id="r1")
    assert decisions.get(conn, b)["supersedes"] == a


def test_unchecked_out_branch_uses_temp_index_and_update_ref(root):
    git(root, "branch", "keep")
    git(root, "switch", "-q", "-c", "work")
    did, before = new_decision_id(), tip(root, "keep")
    res = commit_decision(root, "keep", did, doc(did))
    assert res["status"] == "committed" and res["mode"] == "update-ref"
    assert git(root, "rev-parse", "keep~1").strip() == before
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "keep").split() == [
        f"docs/decisions/{did}.md"]
    assert not (root / "docs").exists() and git(root, "status", "--porcelain") == ""
    assert commit_decision(root, "keep", did, doc(did))["status"] == "already_committed"
    with pytest.raises(MaestroError):
        commit_decision(root, "keep", did, doc(did, "something else"))


def test_concurrent_tip_move_retries_once(root):
    git(root, "branch", "keep")
    stale = tip(root, "keep")
    git(root, "switch", "-q", "keep")
    (root / "other.txt").write_text("o\n")
    git(root, "add", "other.txt")
    git(root, "commit", "-q", "-m", "moved")
    git(root, "switch", "-q", "main")
    moved, did = tip(root, "keep"), new_decision_id()
    res = commit_decision(root, "keep", did, doc(did), expected_tip=stale)
    assert res["status"] == "committed"
    assert git(root, "rev-parse", "keep~1").strip() == moved   # rebuilt on the new tip


def test_checked_out_branch_preserves_other_changes(root):
    (root / "src.py").write_text("staged\n")
    git(root, "add", "src.py")
    (root / "notes.md").write_text("unstaged\n")
    (root / "scratch.txt").write_text("untracked\n")
    status_before = git(root, "status", "--porcelain")
    did, before = new_decision_id(), tip(root)
    res = commit_decision(root, "main", did, doc(did), expected_tip=before)
    assert res["status"] == "committed" and res["mode"] == "worktree"
    assert git(root, "rev-parse", "main~1").strip() == before
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "main").split() == [
        f"docs/decisions/{did}.md"]
    assert git(root, "status", "--porcelain") == status_before   # no 'D' for the decision file
    assert git(root, "diff", "--cached", "--name-only").split() == ["src.py"]
    assert (root / "notes.md").read_text() == "unstaged\n"


def test_linked_worktree_branch(root, tmp_path):
    git(root, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    did = new_decision_id()
    res = commit_decision(root, "side", did, doc(did))
    assert res["status"] == "committed" and res["mode"] == "worktree"
    assert (tmp_path / "side" / f"docs/decisions/{did}.md").exists()
    assert git(tmp_path / "side", "status", "--porcelain") == ""


def test_pending_on_dirty_decisions_dir(root):
    (root / "docs/decisions").mkdir(parents=True)
    (root / "docs/decisions/draft.md").write_text("wip\n")
    did, before = new_decision_id(), tip(root)
    res = commit_decision(root, "main", did, doc(did))
    assert res == {"status": "decision_pending", "reason": "uncommitted_changes_in_decisions",
                   "worktree": str(root), "mode": "worktree"}
    assert tip(root) == before and not (root / f"docs/decisions/{did}.md").exists()


def test_pending_on_rebase_in_progress(root):
    git(root, "switch", "-q", "-c", "topic")
    (root / "src.py").write_text("topic\n")
    git(root, "commit", "-q", "-am", "topic")
    git(root, "switch", "-q", "main")
    (root / "src.py").write_text("main\n")
    git(root, "commit", "-q", "-am", "main")
    git(root, "switch", "-q", "topic")
    import subprocess
    assert subprocess.run(["git", "-C", str(root), "rebase", "main"], capture_output=True).returncode
    did, before = new_decision_id(), tip(root, "topic")
    # During a rebase HEAD is detached; the branch itself is still checked out in this worktree.
    res = commit_decision(root, "topic", did, doc(did))
    assert res["reason"] == "operation_in_progress" and res["mode"] == "worktree", res
    assert tip(root, "topic") == before


def test_pending_on_head_moved(root):
    did, before = new_decision_id(), tip(root)
    res = commit_decision(root, "main", did, doc(did), expected_tip="0" * 40)
    assert res["reason"] == "head_moved" and tip(root) == before


def test_hook_rejects_once_then_retry_commits_once(root):
    hook = root / ".git/hooks/pre-commit"
    hook.write_text('#!/bin/sh\nf="$(git rev-parse --git-dir)/reject-once"\n'
                    'if [ -f "$f" ]; then rm "$f"; echo rejected >&2; exit 1; fi\n')
    hook.chmod(0o755)
    (root / ".git/reject-once").write_text("")
    (root / "src.py").write_text("staged\n")
    git(root, "add", "src.py")
    did, before = new_decision_id(), tip(root)
    res = commit_decision(root, "main", did, doc(did))
    assert res["status"] == "decision_pending" and res["reason"] == "commit_rejected"
    assert tip(root) == before and not (root / f"docs/decisions/{did}.md").exists()
    assert git(root, "status", "--porcelain").splitlines() == ["M  src.py"]
    assert commit_decision(root, "main", did, doc(did))["status"] == "committed"
    assert commit_decision(root, "main", did, doc(did))["status"] == "already_committed"
    assert len(decision_commits(root, did)) == 1


def test_supersedes_rechecked(root):
    git(root, "branch", "keep")
    old = new_decision_id()
    assert commit_decision(root, "keep", old, doc(old))["status"] == "committed"
    first, second = new_decision_id(), new_decision_id()
    assert commit_decision(root, "keep", first, doc(first, "v2", supersedes=old))["status"] == "committed"
    res = commit_decision(root, "keep", second, doc(second, "v2b", supersedes=old))
    assert res["reason"] == "superseded_by_other_decision"
    missing = new_decision_id()
    res = commit_decision(root, "keep", missing, doc(missing, supersedes=new_decision_id()))
    assert res["reason"] == "superseded_decision_missing"
