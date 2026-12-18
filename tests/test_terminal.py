"""P6 `maestro start`: unique tmux session per repo, four areas, attach-only re-runs."""

import shutil
import subprocess
import uuid

import pytest

from maestro import terminal

from conftest import git

VERIFIED = {"has-session", "new-session", "split-window", "select-layout", "send-keys", "attach"}


def make_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "commit", "-q", "--allow-empty", "-m", "init")
    return path


def test_session_name_is_unique_per_repo_and_shared_by_its_worktrees(tmp_path):
    a, b = make_repo(tmp_path / "x" / "proj"), make_repo(tmp_path / "y" / "proj")
    na, nb = terminal.session_name(a), terminal.session_name(b)
    assert na != nb and na.startswith("maestro-proj-") and nb.startswith("maestro-proj-")
    git(a, "worktree", "add", "-q", "-b", "side", str(tmp_path / "wt"))
    assert terminal.session_name(tmp_path / "wt") == na
    weird = make_repo(tmp_path / "z" / "my.repo:1")
    assert all(c.isalnum() or c in "-_" for c in terminal.session_name(weird))


def test_dry_run_plans_four_areas_with_verified_commands_only(repo):
    out = repo.flow("start", "--dry-run", "--run", "r-000000000000")
    verbs = [c[1] for c in out["commands"]]
    assert set(verbs) <= VERIFIED and verbs.count("split-window") == 3 and verbs.count("send-keys") == 4
    assert all(isinstance(c, list) and c[0] == "tmux" for c in out["commands"])
    sends = [c[-2] for c in out["commands"] if c[1] == "send-keys"]
    assert "./dev/flow watch r-000000000000" in sends
    assert any(c.startswith("./dev/flow status r-000000000000 && ./dev/flow questions r-000000000000") for c in sends)
    assert {"./dev/flow tail r-000000000000 --adapter claude", "./dev/flow tail r-000000000000 --adapter codex"} <= set(sends)
    assert not any(" drive " in c and not c.split("&& ")[-1].startswith("echo") for c in sends)  # never starts a run
    assert out["iterm2_hint"] == f"tmux -CC attach -t {out['session']}" and not out["created"]


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_real_tmux_creates_once_then_only_attaches(repo):
    sock = f"maestro-test-{uuid.uuid4().hex[:8]}"   # own server: never touches the user's sessions
    try:
        first = repo.flow("start", "--socket", sock, "--no-attach")
        assert first["created"] and not first["existed"]
        panes = subprocess.run(["tmux", "-L", sock, "list-panes", "-t", f"={first['session']}", "-F", "#{pane_id}"],
                               capture_output=True, text=True, check=True).stdout.split()
        assert len(panes) == 4
        again = repo.flow("start", "--socket", sock, "--no-attach")
        assert again["existed"] and again["commands"] == [] and again["session"] == first["session"]
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
