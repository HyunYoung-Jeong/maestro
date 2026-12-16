"""Adapters against stub CLIs only (tests/fixtures/stub_cli/stub.py). No real model calls."""

import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

from maestro.adapters import (FINDINGS_SCHEMA, UNREPORTED, Budget, FakeAdapter, antigravity, claude,
                              codex, role_config)

STUB = Path(__file__).parent / "fixtures" / "stub_cli" / "stub.py"
FIXTURES = Path(__file__).parent / "fixtures"
PROMPT = '-x starts with a dash, has "double" and \'single\' quotes\nand a second line -- end'
FINDING = {"id": "F-01", "criterion": "AC-1", "severity": "blocking", "location": "a.py::f",
           "condition": "c", "expected": "e", "observed": "o", "evidence": "ev", "verify": "v"}

CFG = {
    "claude": {"role": "claude_reviewer", "adapter": "claude", "model_ref": "opus", "model_id": "stub-opus",
               "effort": "high", "effort_map": {"high": {"flags": ["--effort", "high"]}}},
    "codex": {"role": "codex_reviewer", "adapter": "codex", "model_ref": "astra", "model_id": "stub-astra",
              "effort": "high", "effort_map": {"high": {"flags": ["-c", "model_reasoning_effort=high"]}}},
    "agy": {"role": "strategic_advisor", "adapter": "antigravity", "model_ref": "carbon",
            "model_id": "stub-carbon", "effort": "high", "effort_map": {"high": {"model_id": "stub-carbon-high"}}},
}
MOD = {"claude": claude, "codex": codex, "agy": antigravity}


def claude_out(payload=None, models=True, **extra):
    doc = {"type": "result", "subtype": "success", "is_error": False, "session_id": "sess-1",
           "result": "done", "usage": {"input_tokens": 3}, "total_cost_usd": 0.01, **extra}
    if payload is not None:
        doc["structured_output"] = payload
    if models:
        doc["modelUsage"] = {"stub-opus": {"canonicalModel": "stub-opus-canonical"}}
    return json.dumps(doc)


def codex_out(text):
    return "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "thr-1"}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text, "phase": "final_answer"}},
        {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}]) + "\n"


def agy_out(payload):
    return json.dumps({"conversation_id": "conv-1", "status": "SUCCESS", "structured_output": payload,
                       "usage": {"input_tokens": 7}})


OK_OUT = {"claude": lambda p: claude_out(p), "codex": lambda p: codex_out(json.dumps(p)), "agy": agy_out}


class Stub:
    def __init__(self, tmp: Path, mp):
        self.tmp, self.bin = tmp, tmp / "bin"
        self.bin.mkdir()
        for name in ("claude", "codex", "agy"):
            exe = self.bin / name
            exe.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(STUB)!r}, run_name='__main__')\n")
            exe.chmod(0o755)
        self.home = tmp / "home"
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex" / "auth.json").write_text("{}")
        (self.home / ".codex" / "AGENTS.md").write_text("global rules must not load\n")
        self.packet = tmp / "packet"
        self.packet.mkdir()
        self.out = tmp / "out"
        self.record_path, self.scenario_path = tmp / "record.json", tmp / "scenario.json"
        mp.setenv("PATH", str(self.bin))  # stubs only: a real CLI can never be reached
        mp.setenv("HOME", str(self.home))
        mp.setenv("STUB_RECORD", str(self.record_path))
        mp.setenv("STUB_SCENARIO", str(self.scenario_path))
        self.play()

    def play(self, stdout="", rc=0, **kw):
        self.scenario_path.write_text(json.dumps({"stdout": stdout, "rc": rc, **kw}))

    @property
    def record(self):
        return json.loads(self.record_path.read_text())

    def review(self, which, cfg=None, budget=None, prompt=PROMPT):
        return MOD[which].review(self.packet, FINDINGS_SCHEMA, cfg or CFG[which], budget or Budget(30, 0.5),
                                 prompt=prompt, out_dir=self.out, job_id="J-1")


@pytest.fixture
def stub(tmp_path, monkeypatch):
    return Stub(tmp_path, monkeypatch)


def test_claude_review_argv_env_and_result(stub):
    stub.play(claude_out({"findings": [FINDING]}))
    res = stub.review("claude")
    rec = stub.record
    argv = rec["argv"]
    assert argv[-2:] == ["--", PROMPT]  # rule 1: `--` before the prompt, prompt intact as one element
    for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--json-schema"):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--model") + 1] == "stub-opus"
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--max-budget-usd") + 1] == "0.50"
    assert rec["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert Path(rec["cwd"]).resolve() == stub.packet.resolve()
    assert rec["stdin_devnull"] and rec["stdin"] == ""
    assert res.ok and res.payload == {"findings": [FINDING]}
    assert res.observed_model == "stub-opus-canonical" and res.observed_effort == UNREPORTED
    assert res.requested_model == "stub-opus" and res.requested_effort == "high"
    assert res.session_id == "sess-1" and res.usage["cost_usd"] == 0.01 and res.usage_reason is None
    assert res.env_keys == ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] and res.exit_code == 0
    assert PROMPT not in res.argv and Path(res.stdout_path).is_file()
    assert (Path(res.stdout_path).parent / "prompt.txt").read_text() == PROMPT


def test_claude_unreported_model_and_is_error(stub):
    stub.play(claude_out({"findings": []}, models=False))
    res = stub.review("claude")
    assert res.ok and res.observed_model == UNREPORTED
    stub.play(claude_out({"findings": []}, is_error=True, subtype="error_max_budget_usd"))
    res = stub.review("claude")
    assert res.failure == "aborted" and res.payload is None


def test_codex_review_isolated_home(stub):
    stub.play(codex_out(json.dumps({"findings": [FINDING]})))
    prompt = 'quote "x"\nline two'
    res = stub.review("codex", prompt=prompt)
    rec = stub.record
    argv = rec["argv"]
    assert argv[:2] == ["exec", "--json"] and argv[-1] == prompt
    for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
        assert flag in argv
    assert argv[argv.index("-s") + 1] == "read-only"
    assert argv[argv.index("-m") + 1] == "stub-astra"
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=high"
    assert Path(argv[argv.index("--output-schema") + 1]) == FINDINGS_SCHEMA.resolve()
    assert "-o" not in argv  # unverified in ADR-0002
    home = rec["env"]["CODEX_HOME"]
    assert Path(home) != stub.home / ".codex"
    assert rec["codex_home"] == {"auth.json": {"link": True, "target": str((stub.home / ".codex/auth.json").resolve())}}
    assert not Path(home).exists()  # temp home removed after the call
    assert Path(rec["cwd"]).resolve() == stub.packet.resolve() and rec["stdin_devnull"]
    assert res.ok and res.payload == {"findings": [FINDING]}
    assert res.session_id == "thr-1" and res.observed_model == UNREPORTED and res.usage_reason is None


def test_codex_leading_dash_prompt_stays_positional(stub):
    stub.play(codex_out('{"findings": []}'))
    assert stub.review("codex", prompt="-n oops").ok
    assert stub.record["argv"][-1] == " -n oops"  # `--` is unverified for codex; leading space instead


def test_agy_review_argv(stub):
    stub.play(agy_out({"findings": []}))
    res = stub.review("agy", budget=Budget(12.5))
    argv = stub.record["argv"]
    assert argv[-1] == "-p=" + PROMPT and "-p" not in argv
    assert "--effort" not in argv
    assert argv[argv.index("--model") + 1] == "stub-carbon-high"
    assert argv[argv.index("--print-timeout") + 1] == "13s"
    assert argv[argv.index("--mode") + 1] == "plan" and "--sandbox" in argv
    assert Path(stub.record["cwd"]).resolve() == stub.packet.resolve()
    assert res.ok and res.payload == {"findings": []} and res.session_id == "conv-1"
    assert res.observed_model == UNREPORTED


def test_agy_refuses_effort_flag_and_missing_suffix(stub):
    cfg = {**CFG["agy"], "effort_map": {"high": {"model_id": "m-high", "flags": ["--effort", "high"]}}}
    assert stub.review("agy", cfg=cfg).failure == "unconfigured"
    cfg = {**CFG["agy"], "effort_map": {"high": {}}}
    assert stub.review("agy", cfg=cfg).failure == "unconfigured"
    assert not stub.record_path.exists()


@pytest.mark.parametrize("which", ["claude", "codex", "agy"])
def test_real_empty_result(stub, which):
    stub.play(OK_OUT[which]({"findings": []}))
    res = stub.review(which)
    assert res.ok and res.payload == {"findings": []}


@pytest.mark.parametrize("which", ["claude", "codex", "agy"])
@pytest.mark.parametrize("case,kind", [
    ("nonzero", "nonzero_exit"), ("empty", "missing_result"), ("garbage", "malformed_json"),
    ("bad_schema", "schema_violation")])
def test_failures_are_never_empty_findings(stub, which, case, kind):
    bad = {"findings": [{**FINDING, "severity": "critical"}]}
    stub.play(**{"nonzero": dict(stdout=OK_OUT[which]({"findings": []}), rc=1, stderr="boom"),
                 "empty": dict(stdout=""), "garbage": dict(stdout="not json {"),
                 "bad_schema": dict(stdout=OK_OUT[which](bad))}[case])
    res = stub.review(which)
    assert res.failure == kind and res.payload is None and not res.ok


def test_missing_structured_output_and_codex_malformed_final(stub):
    stub.play(claude_out(None))
    assert stub.review("claude").failure == "missing_result"
    stub.play(codex_out("I think it is fine"))
    assert stub.review("codex").failure == "malformed_json"
    stub.play(codex_out('{"findings": []}').rsplit("\n", 2)[0] + "\n")  # no turn.completed
    assert stub.review("codex").failure == "aborted"
    stub.play(json.dumps({"conversation_id": "", "status": "ERROR", "error": "x"}))
    assert stub.review("agy").failure == "aborted"


def test_timeout_kills_process_group(stub):
    stub.play(claude_out({"findings": []}), sleep=60, child=True)
    t = time.monotonic()
    res = stub.review("claude", budget=Budget(1.5, 0.5))
    assert res.failure == "timeout" and res.payload is None and res.exit_code is None
    assert time.monotonic() - t < 15
    child = stub.record["child_pid"]
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild survived the timeout")


def test_missing_executable(stub, monkeypatch, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    for which in MOD:
        assert stub.review(which).failure == "missing_executable"


def test_unconfigured_role_refused_without_spawning(stub):
    doc = yaml.safe_load((FIXTURES / "models.yaml").read_text())
    for which, role in (("claude", "claude_reviewer"), ("agy", "strategic_advisor")):
        res = stub.review(which, cfg=role_config(doc, role))
        assert res.failure == "unconfigured" and "model_id is null" in res.failure_detail
    # astra is configured but has no effort_map yet -> still refused
    assert stub.review("codex", cfg=role_config(doc, "codex_reviewer")).failure == "unconfigured"
    assert stub.review("codex", cfg={**CFG["codex"], "effort_map": {"high": "unsupported"}}
                       ).failure == "unsupported_effort"
    assert stub.review("claude", cfg={**CFG["claude"], "effort_map": {"high": {"flags": ["--bogus", "x"]}}}
                       ).failure == "unconfigured"
    assert stub.review("claude", budget=Budget(30)).failure == "unconfigured"  # no budget cap
    assert stub.review("codex", cfg=CFG["claude"]).failure == "unconfigured"  # adapter mismatch
    assert not stub.record_path.exists()


def test_claude_implement_start_resume_and_budget_overrun(stub, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    cfg = {**CFG["claude"], "role": "claude_lead"}
    kw = dict(prompt=PROMPT, out_dir=stub.out, job_id="J-2", budget=Budget(30, 0.5))
    stub.play(claude_out())
    res = claude.implement(wt, stub.packet, cfg, **kw)
    argv = stub.record["argv"]
    assert res.ok and res.payload == {"result": "done"}
    assert uuid.UUID(argv[argv.index("--session-id") + 1]) and argv[-2:] == ["--", PROMPT]
    assert res.session_id == "sess-1"  # the id the CLI reports wins over the pre-assigned one
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits" and "--safe-mode" in argv
    assert "--strict-mcp-config" in argv and argv[argv.index("--tools") + 1] == "Read,Edit,Write,Glob,Grep"
    assert "Bash" not in " ".join(argv)                           # ADR-0006: no Bash for the lead
    assert stub.record["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert Path(stub.record["cwd"]).resolve() == wt.resolve()
    stub.play(claude_out(is_error=True, subtype="error_max_budget_usd"), rc=1)
    res = claude.implement(wt, stub.packet, cfg, session="sess-1", **kw)
    argv = stub.record["argv"]
    assert argv[argv.index("--resume") + 1] == "sess-1" and "--session-id" not in argv
    assert res.failure == "nonzero_exit" and res.session_id == "sess-1"
    assert res.extra["subtype"] == "error_max_budget_usd" and res.usage is not None


def test_codex_implement_is_always_a_fresh_isolated_exec(stub, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    cfg = {**CFG["codex"], "role": "codex_lead"}
    kw = dict(prompt="do it", out_dir=stub.out, job_id="J-3", budget=Budget(30))
    stub.play(codex_out("changed calc.py"))
    res = codex.implement(wt, stub.packet, cfg, **kw)
    argv = stub.record["argv"]
    assert res.ok and res.session_id == "thr-1" and res.payload == {"result": "changed calc.py"}
    assert argv[argv.index("-s") + 1] == "workspace-write" and "--ephemeral" not in argv
    assert "--ignore-user-config" in argv and "--ignore-rules" in argv and argv[-1] == "do it"
    assert Path(stub.record["cwd"]).resolve() == wt.resolve()
    home = stub.record["codex_home"]
    assert list(home) == ["auth.json"] and home["auth.json"]["link"]  # only the auth symlink
    res = codex.implement(wt, stub.packet, cfg, session="thr-1", **kw)  # never `exec resume`
    assert "resume" not in stub.record["argv"] and stub.record["argv"][:2] == ["exec", "--json"]
    assert res.extra["resume"].startswith("not used")


def test_fake_adapter_scenario_and_counting(tmp_path):
    wt = tmp_path / "wt"
    rev = {**CFG["claude"], "model_id": None}  # fake ignores null model_id and uses its own IDs
    lead = {**CFG["codex"], "role": "codex_lead"}
    fake = FakeAdapter({("claude_reviewer", 1): {"findings": [FINDING]},
                        ("claude_reviewer", 2): {"failure": "malformed_json"},
                        ("claude_reviewer", 3): {"delay": 5},
                        "codex_lead": {"write": {"calc.py": "x = 1\n"}}})
    kw = dict(prompt="p", out_dir=tmp_path, job_id="J")
    r1 = fake.review(tmp_path, FINDINGS_SCHEMA, rev, Budget(1), **kw)
    r2 = fake.review(tmp_path, FINDINGS_SCHEMA, rev, Budget(1), **kw)
    r3 = fake.review(tmp_path, FINDINGS_SCHEMA, rev, Budget(1), **kw)
    r4 = fake.review(tmp_path, FINDINGS_SCHEMA, rev, Budget(1), **kw)
    assert r1.payload == {"findings": [FINDING]} and r1.requested_model == "fake:opus"
    assert r2.failure == "malformed_json" and r2.payload is None
    assert r3.failure == "timeout"
    assert r4.ok and r4.payload == {"findings": []}
    imp = fake.implement(wt, tmp_path, lead, **kw)
    assert imp.ok and (wt / "calc.py").read_text() == "x = 1\n"
    assert fake.count("review", "claude_reviewer") == 4 and fake.count("implement") == 1 and fake.count() == 5
    bad = FakeAdapter({"claude_reviewer": {"findings": [{"id": "F-1"}]}})
    assert bad.review(tmp_path, FINDINGS_SCHEMA, rev, Budget(1), **kw).failure == "schema_violation"


# --- Codex review of P5: envelope/event-stream strictness, malformed nesting, launch failure ------

@pytest.mark.parametrize("extra", [{"subtype": "error_max_budget_usd"}, {"is_error": None},
                                   {"type": "assistant"}, {"subtype": "error_during_execution"}])
def test_claude_exit0_non_success_envelope_is_a_failure(stub, extra):
    """Item 6: success is only type=result, subtype=success, is_error=false (Step 0 / P5 outputs)."""
    out = json.loads(claude_out({"findings": []}, **extra))
    if extra.get("is_error", False) is None:
        del out["is_error"]                                   # is_error missing
    stub.play(json.dumps(out), rc=0)
    res = stub.review("claude")
    assert res.failure == "aborted" and res.payload is None
    assert f"subtype={out['subtype']!r}" in res.failure_detail


def _events(*evs):
    return "\n".join(json.dumps(e) for e in evs) + "\n"


MSG = lambda text, phase: {"type": "item.completed", "item": {"type": "agent_message", "text": text, "phase": phase}}
OK_JSON = json.dumps({"findings": []})


@pytest.mark.parametrize("stream, kind", [
    (_events({"type": "turn.started"}, MSG(OK_JSON, "commentary"), {"type": "turn.completed"}), "missing_result"),
    (_events({"type": "turn.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": OK_JSON}},
             {"type": "turn.completed"}), "missing_result"),
    # a final answer of an earlier turn does not count for a later turn without one
    (_events({"type": "turn.started"}, MSG(OK_JSON, "final_answer"), {"type": "turn.completed"},
             {"type": "turn.started"}, MSG("thinking", "commentary"), {"type": "turn.completed"}), "missing_result"),
    (_events({"type": "turn.started"}, MSG(OK_JSON, "final_answer")), "aborted"),   # no turn.completed
])
def test_codex_accepts_only_the_final_answer_of_the_last_completed_turn(stub, stream, kind):
    """Item 7: commentary never counts; the answer must follow from a completed last turn."""
    stub.play(stream)
    res = stub.review("codex")
    assert res.failure == kind and res.payload is None


def test_codex_final_answer_after_commentary_is_used(stub):
    stub.play(_events({"type": "turn.started"}, MSG("looking around", "commentary"),
                      MSG(json.dumps({"findings": [FINDING]}), "final_answer"), {"type": "turn.completed"}))
    res = stub.review("codex")
    assert res.ok and res.payload == {"findings": [FINDING]}


@pytest.mark.parametrize("which, stdout", [
    ("claude", json.dumps({"type": "result", "subtype": "success", "is_error": False, "modelUsage": [1],
                           "structured_output": {"findings": []}})),
    ("codex", _events({"type": "turn.started"}, {"type": "item.completed", "item": [1]}, {"type": "turn.completed"})),
    ("codex", _events([1, 2])),
])
def test_malformed_nested_output_is_malformed_json(stub, which, stdout):
    """Item 8: odd nesting never raises out of the adapter."""
    stub.play(stdout)
    res = stub.review(which)
    assert res.failure == "malformed_json" and "Error" in res.failure_detail


def test_launch_failure_after_which_is_a_failure(stub):
    """Item 9: Popen can fail (bad interpreter) after shutil.which found the file."""
    (stub.bin / "claude").write_text("#!/nonexistent/interpreter\n")
    res = stub.review("claude")
    assert res.failure == "launch_failed" and res.payload is None and "FileNotFoundError" in res.failure_detail
