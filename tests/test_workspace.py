"""workspace.py against real git in tmp repos: worktrees, scope checks, candidate freeze."""

import pytest

from maestro import MaestroError
from maestro.workspace import create_worktree, freeze_candidate, remove_worktree, scope_check

from conftest import git


@pytest.fixture
def base(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".maestro/\n*.log\n")
    for rel in ("src/app.py", "tests/test_a.py", "tests_old/x.py", "-dash file.txt"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel + "\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root, git(root, "rev-parse", "HEAD").strip()


def wt(root, sha, task):
    return root / create_worktree(root, "r1", task, sha)["path"]


def commit_all(path, msg="w"):
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", msg)


def kinds(result):
    return sorted((v["path"], v["kind"]) for v in result["violations"])


def test_worktree_creation_is_idempotent(base):
    root, sha = base
    first = create_worktree(root, "r1", "t1", sha)
    assert first["branch"] == "maestro/r1/t1"
    assert git(root, "rev-parse", "maestro/r1/t1").strip() == sha
    assert create_worktree(root, "r1", "t1", sha) == first
    (root / "src/app.py").write_text("changed\n")
    commit_all(root)
    with pytest.raises(MaestroError) as e:
        create_worktree(root, "r1", "t1", git(root, "rev-parse", "HEAD").strip())
    assert e.value.code == "worktree_mismatch"
    with pytest.raises(MaestroError):
        create_worktree(root, "r1", "../x", sha)
    remove_worktree(root, "r1", "t1", delete_branch=True)
    assert not (root / first["path"]).exists()


def test_two_test_workers_in_scope_pass(base):
    root, sha = base
    a, b = wt(root, sha, "sonnet"), wt(root, sha, "codex")
    (a / "tests/test_new.py").write_text("x\n")
    commit_all(a)
    (b / "tests/test_a.py").write_text("y\n")
    commit_all(b)
    for task, path in (("sonnet", a), ("codex", b)):
        res = scope_check(root, task, sha, ["tests/"], worktree=path)
        assert res["ok"] and res["changes"], res


def test_out_of_scope_changes_hold_only_that_worker(base):
    root, sha = base
    good, new, dele, ren = (wt(root, sha, t) for t in ("good", "new", "del", "ren"))
    (good / "tests/ok.py").write_text("ok\n")
    commit_all(good)
    (new / "tests/ok.py").write_text("ok\n")
    (new / "src/added.py").write_text("x\n")
    commit_all(new)
    git(dele, "rm", "-q", "--", "-dash file.txt")
    commit_all(dele)
    git(ren, "mv", "tests/test_a.py", "tests_old/test_a.py")  # crosses tests/ -> tests_old/
    commit_all(ren)
    owned = ["tests/"]
    assert scope_check(root, "good", sha, owned, worktree=good)["ok"]
    assert kinds(scope_check(root, "new", sha, owned, worktree=new)) == [("src/added.py", "A")]
    assert kinds(scope_check(root, "del", sha, owned, worktree=dele)) == [("-dash file.txt", "D")]
    r = scope_check(root, "ren", sha, owned, worktree=ren)
    assert kinds(r) == [("tests_old/test_a.py", "R-to")]
    assert {c["path"] for c in r["changes"]} == {"tests/test_a.py", "tests_old/test_a.py"}
    v = r["violations"][0]
    assert v["task_id"] == "ren" and v["owned_paths"] == ["tests/"]
    # Rename out of scope from the other side, checked by ref (no worktree).
    r = scope_check(root, "ren", sha, ["tests_old/"], candidate_ref="maestro/r1/ren")
    assert kinds(r) == [("tests/test_a.py", "R-from")]
    with pytest.raises(MaestroError):
        freeze_candidate(root, root / ".maestro/runs/r1", "r1", "new", sha, new, owned)


def test_uncommitted_changes_are_reported(base):
    root, sha = base
    w = wt(root, sha, "t")
    (w / "tests/test_a.py").write_text("unstaged\n")
    (w / "tests/staged é.py").write_text("s\n")
    git(w, "add", "--", "tests/staged é.py")
    (w / "src/untracked file.py").write_text("u\n")
    (w / "ignored.log").write_text("ignored\n")
    res = scope_check(root, "t", sha, ["tests/"], worktree=w)
    assert not res["ok"]
    assert sorted((c["path"], c["source"]) for c in res["uncommitted"]) == [
        ("src/untracked file.py", "untracked"), ("tests/staged é.py", "staged"),
        ("tests/test_a.py", "unstaged")]
    assert kinds(res) == [("src/untracked file.py", "A")]
    with pytest.raises(MaestroError) as e:
        freeze_candidate(root, root / ".maestro/runs/r1", "r1", "t", sha, w, ["tests/"])
    assert e.value.code == "candidate_not_ready" and len(e.value.details["uncommitted"]) == 3


def test_candidate_id_stable_on_retry_and_tracks_artifacts(base, tmp_path):
    root, sha = base
    w = wt(root, sha, "t")
    (w / "tests/test_a.py").write_text("changed\n")
    commit_all(w)
    run_dir = root / ".maestro/runs/r1"
    art = tmp_path / "plot.png"
    art.write_bytes(b"\x89PNG one")
    first = freeze_candidate(root, run_dir, "r1", "t", sha, w, ["tests/"], {"plot": art})
    again = freeze_candidate(root, run_dir, "r1", "t", sha, w, ["tests/"], {"plot": art})
    assert first == again
    doc = first["candidate"]
    assert doc["candidate_sha"] == git(w, "rev-parse", "HEAD").strip()
    assert doc["changes"] == [{"path": "tests/test_a.py", "kind": "M", "source": "committed"}]
    diff = (run_dir / next(p for p in first["files"] if p.endswith("change.diff"))).read_text()
    assert "+changed" in diff
    art.write_bytes(b"\x89PNG two")
    changed = freeze_candidate(root, run_dir, "r1", "t", sha, w, ["tests/"], {"plot": art})
    assert changed["candidate"]["candidate_id"] != doc["candidate_id"]
    assert changed["candidate"]["candidate_sha"] == doc["candidate_sha"]
