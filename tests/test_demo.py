"""`flow demo --fake` end to end in both directions (fake adapters, detached workers)."""

import json

import pytest

from maestro.cli import main


@pytest.mark.parametrize("execution,lead,reviewer", [("claude_lead", "claude", "codex"),
                                                     ("codex_lead", "codex", "claude")])
def test_demo(tmp_path, capsys, execution, lead, reviewer):
    assert main(["demo", "--fake", "--execution", execution, "--dir", str(tmp_path / "d")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["final_state"] == "done"
    assert out["lead"] == f"{lead}_lead" and out["reviewer"] == f"{reviewer}_reviewer"
    assert out["reviewed_sha"] == out["final_sha"] == out["candidate_shas"][-1]
    assert len(set(out["candidate_shas"])) == 2
    assert [r["findings"] for r in out["rounds"]] == [["F-01"], []]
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
