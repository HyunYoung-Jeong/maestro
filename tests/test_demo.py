"""`flow demo --fake` end to end in both directions (fake adapters, detached workers)."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from maestro import reviews, sandbox, store
from maestro.cli import main

STUB = Path(__file__).parent / "fixtures" / "stub_cli" / "demo_stub.py"
# real-mode reviewers run under the OS sandbox by default (ADR-0008): macOS sandbox-exec only
needs_seatbelt = pytest.mark.skipif(sandbox.problem() is not None, reason=f"{sandbox.problem()}")


@pytest.fixture
def stub_clis(tmp_path, monkeypatch):
    """claude/codex/agy stubs are the only CLIs on PATH; a real CLI can never be reached."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("claude", "codex", "agy"):
        exe = bin_ / name
        exe.write_text(f"#!{sys.executable}\nimport os, runpy\nos.environ['STUB_NAME'] = {name!r}\n"
                       f"runpy.run_path({str(STUB)!r}, run_name='__main__')\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{Path(shutil.which('git')).parent}")
    for name in ("claude", "codex"):
        assert Path(shutil.which(name)).parent == bin_
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MAESTRO_ADAPTERS", raising=False)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("STUB_LOG", str(log))

    def calls():  # the log, plus records a sandboxed stub could only print (see demo_stub.py)
        out = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        for f in tmp_path.glob("d/.maestro/runs/*/reviews/**/attempts/*/stdout"):
            out += [json.loads(line)["record"] for line in f.read_text().splitlines() if '"stub.log"' in line]
        return sorted(out, key=lambda c: c["t"])
    return calls


@pytest.mark.parametrize("execution,lead,reviewer", [("claude_lead", "claude", "codex"),
                                                     ("codex_lead", "codex", "claude")])
def test_demo(tmp_path, capsys, execution, lead, reviewer):
    assert main(["demo", "--fake", "--execution", execution, "--dir", str(tmp_path / "d")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["final_state"] == "done"
    assert out["lead"] == f"{lead}_lead" and out["reviewer"] == f"{reviewer}_reviewer"
    assert out["reviewed_sha"] == out["final_sha"] == out["candidate_shas"][-1]
    assert len(set(out["candidate_shas"])) == 2
    assert [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []]
    assert out["states_visited"] == ["draft", "specified", "implementing", "validating", "reviewing", "responding",
                                     "implementing", "validating", "reviewing", "responding", "done"]
    assert out["invocations"] == {f"{lead}_lead.implement": 2, f"{reviewer}_reviewer.review": 2}


def test_demo_needs_fake_and_empty_dir(tmp_path, capsys):
    assert main(["demo"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "fake_required"
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "x").write_text("x")
    assert main(["demo", "--fake", "--dir", str(tmp_path / "d")]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "demo_dir_not_empty"


@needs_seatbelt
@pytest.mark.parametrize("execution,lead,reviewer", [("claude_lead", "claude", "codex"),
                                                     ("codex_lead", "codex", "claude")])
def test_demo_real_against_stub_clis(tmp_path, capsys, stub_clis, execution, lead, reviewer):
    assert main(["demo", "--real", "--execution", execution, "--dir", str(tmp_path / "d")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "real" and out["final_state"] == "done" and out["reviewed_sha_equals_final"]
    assert [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []]
    assert out["invocations"] == {f"{lead}_lead.implement": 2, f"{reviewer}_reviewer.review": 2}
    assert {c["adapter"] for c in out["invocation_details"]} == {lead, reviewer}
    calls = stub_clis()
    assert [c["name"] for c in calls] == [lead, reviewer, lead, reviewer]
    assert [c["prompt_has_f01"] for c in calls if c["name"] == lead] == [False, True]  # findings carried
    wt = Path(out["demo_dir"]) / ".maestro" / "worktrees" / out["run_id"] / "T-1"
    for c in calls:
        is_lead = c["name"] == lead
        assert (Path(c["cwd"]).resolve() == wt.resolve()) == is_lead          # leads in the worktree
        # reviewers run in a fresh packet dir outside the project: no path back to the run dir/DB (P7 item 1)
        assert ("maestro-packet-" in c["cwd"]
                and not Path(c["cwd"]).resolve().is_relative_to(Path(out["demo_dir"]).resolve())) != is_lead
        assert c["env"]["PWD"] is None and c["env"]["OLDPWD"] is None
        if c["name"] == "claude":
            assert c["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
            assert not is_lead or c["argv"][c["argv"].index("--tools") + 1] == "Read,Edit,Write,Glob,Grep"
            assert c["argv"][c["argv"].index("--model") + 1] == "sonnet"
            assert c["argv"][c["argv"].index("--max-budget-usd") + 1] == "0.50"
        else:
            assert "resume" not in c["argv"] and c["env"]["CODEX_HOME"]
            assert c["argv"][c["argv"].index("-m") + 1] == "gpt-6.3-astra"
            # reviewer: its own sandbox swapped for the outer one, which really denied the log write
            assert c["argv"][c["argv"].index("-s") + 1] == ("workspace-write" if is_lead else "danger-full-access")
            assert c.get("log_write_denied", False) is not is_lead
    rows = [json.loads(r[0]) for r in store.connect(Path(out["demo_dir"]) / ".maestro").execute(
        "SELECT result FROM invocations")]
    for r in rows:  # only reviewers are wrapped, and the row says so
        wrapped = r["argv"][:2] == [sandbox.SANDBOX_EXEC, "-f"]
        assert wrapped == r["role"].endswith("_reviewer") == (r["extra"].get("sandbox") == "outer_seatbelt")
    db = store.connect(Path(out["demo_dir"]) / ".maestro")
    labels = {json.loads(r[0])["isolation_level"] for r in db.execute(
        "SELECT payload FROM events WHERE type IN ('validation_passed','review_phase_started')")}
    routing = json.loads((Path(out["demo_dir"]) / ".maestro" / "runs" / out["run_id"] / "routing-v1.json").read_text())
    assert labels == {sandbox.OS_LABEL} and routing["review_isolation"] == "os"        # pinned at submit
    log = store.connect(Path(out["demo_dir"]) / ".maestro").execute(
        "SELECT DISTINCT 1 FROM events WHERE type='run_created'").fetchall()
    assert log
    authors = {line for line in __import__("subprocess").run(
        ["git", "-C", str(wt), "log", "--format=%an <%ae>", "main.."], capture_output=True, text=True,
    ).stdout.splitlines()}
    assert authors == {"maestro-runtime <maestro@localhost.invalid>"}


@needs_seatbelt
def test_demo_real_rounds_run_out_needs_decision(tmp_path, capsys, stub_clis, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "always_find")
    assert main(["demo", "--real", "--dir", str(tmp_path / "d")]) == 2      # a stop is not a success
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["final_state"] == "needs_decision"
    assert out["outcome"] == {"stopped": "needs_decision", "question_id": "Q-1"}  # a checkpoint question was asked
    assert out["next_command"].startswith("./dev/flow decide") and len(out["rounds"]) == 2


def test_demo_real_call_cap_needs_decision(tmp_path, capsys, stub_clis, monkeypatch):
    monkeypatch.setattr(reviews, "real_cap", lambda conn, root, run_id: 1)  # in-process worker below
    monkeypatch.setattr(reviews, "spawn", lambda root, conn, run_id, job_id: reviews.run_job(
        root, store.connect(root / ".maestro"), run_id, job_id))
    assert main(["demo", "--real", "--dir", str(tmp_path / "d")]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["final_state"] == "needs_decision" and out["outcome"]["stopped"] == "review_job_failed"
    assert out["invocations"] == {"claude_lead.implement": 1}          # never a silent extra call
    assert len(stub_clis()) == 1 and out["next_command"].startswith("./dev/flow decide")


def test_doctor_is_offline_and_reports_roles(repo, capsys, stub_clis):
    assert main(["doctor"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["clis"]["claude"]["output"] == "claude stub 0.0" and out["clis"]["antigravity"]["ok"]
    assert stub_clis() == []                                           # --version only, no model call
    roles = out["models"]["roles"]
    assert roles["codex_lead"]["real_status"].startswith("unconfigured: no effort_map")
    assert roles["claude_lead"]["real_status"] == "unconfigured: model_id is null"
    caps = {c["capability"]: c["status"] for c in out["capabilities"]}
    assert caps["codex lead resume (exec resume) for writing"] == "unavailable"
    assert {"enforced", "unavailable", "unverified"} <= set(caps.values())
    assert isinstance(out["sqlite"]["fts5_trigram"], bool) and out["schemas"]["status"] == "ok"
