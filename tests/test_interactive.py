"""Interactive controller (ADR-0014): leads run in a (stub) app inside a real tmux pane."""

import json
import shutil
import sqlite3
import time
from pathlib import Path
import subprocess
import uuid

import pytest

from maestro import terminal
from maestro.cli import main

from test_demo import needs_seatbelt, stub_clis  # noqa: F401  (fixture)

needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


@pytest.fixture
def sock():
    name = f"maestro-test-{uuid.uuid4().hex[:8]}"   # own server: never touches the user's sessions
    yield name
    subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True)


@needs_tmux
@needs_seatbelt
@pytest.mark.parametrize("execution,lead", [("claude_lead", "claude"), ("codex_lead", "codex")])
def test_interactive_lead_runs_in_its_pane_and_continues_the_session(tmp_path, capsys, stub_clis, sock,
                                                                     execution, lead):
    d = tmp_path / "d"
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--execution", execution, "--dir", str(d)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["final_state"] == "done", out
    assert [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []]
    studio = json.loads((d / ".maestro" / "studio.json").read_text())
    assert studio["socket"] == sock and set(studio["panes"]) == set(terminal.STUDIO_PANES)
    leads = [c for c in stub_clis() if c["name"] == lead and "-p" not in c["argv"] and c["argv"][:1] != ["exec"]]
    assert len(leads) == 1  # one app: round 2 (the F-01 fix) was typed into the same session
    with sqlite3.connect(d / ".maestro" / "state.sqlite3") as db:
        rows = [json.loads(r) for (r,) in db.execute("SELECT result FROM invocations WHERE method='implement' ORDER BY id")]
        reviews = [json.loads(r) for (r,) in db.execute("SELECT result FROM invocations WHERE method='review' ORDER BY id")]
    assert [r["extra"].get("continued", False) for r in rows] == [False, True]
    assert all(r["extra"]["controller"] == "interactive" and r["failure"] is None for r in rows + reviews)
    reviewer = "codex" if lead == "claude" else "claude"
    assert [r["adapter"] for r in reviews] == [reviewer, reviewer]
    assert all(r["extra"]["sandbox"] == "outer_seatbelt" and "maestro-studio" in r["cwd"] for r in reviews)


@needs_tmux
@needs_seatbelt
def test_a_chatty_reviewer_is_asked_once_more_for_json(tmp_path, capsys, stub_clis, sock, monkeypatch):
    monkeypatch.setenv("STUB_TUI", "chatty")
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--dir", str(tmp_path / "d")])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []], out


@needs_tmux
def test_an_app_that_exits_fails_the_turn_instead_of_hanging(tmp_path, capsys, stub_clis, sock, monkeypatch):
    monkeypatch.setenv("STUB_TUI", "exit")
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--dir", str(tmp_path / "d")])
    out = json.loads(capsys.readouterr().out)
    assert rc != 0 and out.get("final_state") != "done"
    assert out["outcome"]["failure"] == "aborted"  # the app's exit ended the wait at once


@needs_tmux
def test_studio_is_reused_and_drive_is_typed_into_the_console(tmp_path, sock, monkeypatch, capsys):
    root = tmp_path / "p"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", "/nonexistent-bin:" + "/usr/bin:/bin:" + str(Path(shutil.which("tmux")).parent))
    assert main(["start", "--studio", "--socket", sock, "--no-attach"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["created"] and first["window"] == "studio" and set(first["panes"]) == set(terminal.STUDIO_PANES)
    assert main(["start", "--studio", "--socket", sock, "--no-attach", "--drive", "r-0123456789ab"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert not second["created"] and second["panes"] == first["panes"]
    time.sleep(0.5)
    console = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", first["panes"]["console"]],
                             capture_output=True, text=True).stdout
    assert "./dev/flow drive r-0123456789ab" in console
    conductor = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", first["panes"]["conductor"]],
                               capture_output=True, text=True).stdout
    assert "agy is not installed" in conductor  # no agy on this PATH: the pane says so, nothing is started
    assert main(["start", "--studio", "--socket", sock, "--no-attach", "--drive", "nope"]) != 0
