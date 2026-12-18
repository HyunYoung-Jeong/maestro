"""`maestro tail`: following one provider's model calls in a run (stream formats as recorded)."""

import json

from maestro import live
from maestro.adapters import claude as claude_adapter
from pathlib import Path

from maestro.adapters.base import new_result


def J(*events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


# shapes as recorded from claude 2.1.352 (-p --output-format stream-json --verbose) and codex exec --json
CLAUDE = J({"type": "system", "subtype": "init", "model": "sonnet", "session_id": "s"},
           {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the packet."},
                                                         {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}},
           {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x", "is_error": False}]}},
           {"type": "rate_limit_event"},
           {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": 0.0142,
            "result": "ok", "session_id": "s", "structured_output": {"word": "canary"}, "modelUsage": {}})
CODEX = J({"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
          {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "I'll check\nthe tests."}},
          {"type": "item.started", "item": {"type": "command_execution", "command": "/bin/zsh -lc 'ls tests'"}},
          {"type": "item.completed", "item": {"type": "command_execution", "command": "x", "exit_code": 0}},
          {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "{\"findings\":[]}"}},
          {"type": "turn.completed", "usage": {"output_tokens": 812}})


def show(adapter, text):
    return [x for line in text.splitlines() for x in live.render(adapter, line)]


def test_render_claude_and_codex_events():
    assert show("claude", CLAUDE) == ["session started (sonnet)", "Reading the packet.",
                                      '> Read {"file_path": "a.py"}', "  < ok", "done (2 turns $0.0142)"]
    assert show("codex", CODEX) == ["session started", "I'll check the tests.", "$ /bin/zsh -lc 'ls tests'",
                                    "  exit 0", 'answer: {"findings":[]}', "done (812 output tokens)"]
    assert live.render("antigravity", "plain text") == ["plain text"]
    assert live.render("claude", json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "key sk-ant-abcdefghijklmnopqrstuvwxyz0123"}]}}))[0].count("[REDACTED]") == 1


def test_claude_result_is_read_from_the_stream():
    res = new_result("claude", {}, "j", "A-1", Path("."))
    doc = claude_adapter._envelope(res, CLAUDE)
    assert doc["structured_output"] == {"word": "canary"} and res.session_id == "s" and not res.failure
    res = new_result("claude", {}, "j", "A-2", Path("."))  # killed before the result line
    assert claude_adapter._envelope(res, CLAUDE.split('{"type": "result"')[0]) is None and res.failure


def attempt(run_dir, rel, adapter, stdout, mtime):
    import os
    d = run_dir / rel
    d.mkdir(parents=True)
    (d / "prompt.txt").write_text("p")
    (d / "adapter").write_text(adapter)
    (d / "stdout").write_text(stdout)
    os.utime(d / "adapter", (mtime, mtime))
    return d


def test_follow_shows_one_providers_attempts_in_order(tmp_path):
    run = tmp_path / "r-1"
    attempt(run, "lead/T-1/attempts/A-2", "claude", CLAUDE, 2)
    attempt(run, "reviews/T-1/codex/R-1/initial/j-1/attempts/A-3", "codex", CODEX, 3)
    attempt(run, "lead/T-1/attempts/A-1", "claude", J({"type": "system", "subtype": "init", "model": "m"})
            + '{"type": "assist', 1)  # an unfinished line is not shown until the attempt is over
    lines = []
    live.follow(run, "claude", lambda: True, out=lines.append, once=True)
    assert lines[0] == "── claude · lead T-1 · A-1 ──" and lines[1] == "  session started (m)"
    assert lines[3] == "── claude · lead T-1 · A-2 ──" and lines[-1] == "  done (2 turns $0.0142)"
    lines = []
    live.follow(run, "codex", lambda: True, out=lines.append, once=True)
    assert lines[0] == "── codex · review T-1 R-1 initial · A-3 ──" and len(lines) == 7


def test_follow_waits_for_a_running_attempt_then_stops_with_the_run(tmp_path):
    run = tmp_path / "r-1"
    d = attempt(run, "lead/T-1/attempts/A-1", "codex", CODEX.split('{"type": "item.completed", "item": {"type": "agent_message", "phase": "final')[0], 1)
    polls, lines = [], []

    def finished():
        polls.append(1)
        if len(polls) == 2:  # the call writes the rest of its stream, then the run ends
            with open(d / "stdout", "a") as f:
                f.write(CODEX.split("\n", 4)[-1])
        return len(polls) >= 3

    live.follow(run, "codex", finished, out=lines.append, poll_s=0)
    assert lines[-1] == "  done (812 output tokens)" and sum(l.startswith("──") for l in lines) == 1


# --- regressions from the Codex review of this branch ---

def test_only_the_last_stream_line_can_make_a_claude_call_succeed():
    ok = json.loads(CLAUDE.splitlines()[-1])
    res = new_result("claude", {}, "j", "A-3", Path("."))
    assert claude_adapter._envelope(res, CLAUDE + '{"type": "result", "subtype": "err') is None and res.failure
    sep = {**ok, "result": "line\u2028separator"}  # U+2028 inside a JSON string is not a line break
    res = new_result("claude", {}, "j", "A-4", Path("."))
    stream = CLAUDE.rsplit("\n", 2)[0] + "\n" + json.dumps(sep, ensure_ascii=False) + "\n"
    assert claude_adapter._envelope(res, stream)["result"] == "line\u2028separator" and not res.failure


def test_concurrent_attempts_lose_no_output(tmp_path):
    run = tmp_path / "r-1"
    a = attempt(run, "lead/T-1/attempts/A-1", "claude", J({"type": "system", "subtype": "init", "model": "m"}), 1)
    b = attempt(run, "lead/T-2/attempts/A-2", "claude", "", 2)
    polls, lines = [], []

    def finished():
        polls.append(1)
        if len(polls) == 2:  # the older attempt finishes after the newer one started
            with open(a / "stdout", "a") as f:
                f.write(J({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1}))
            with open(b / "stdout", "a") as f:
                f.write(J({"type": "system", "subtype": "init", "model": "n"}))
        return len(polls) >= 3

    live.follow(run, "claude", finished, out=lines.append, poll_s=0)
    assert "  done (1 turns)" in lines and "  session started (n)" in lines
    assert lines.count("── claude · lead T-1 · A-1 ──") == 2  # switched back to show A-1's result


def test_missing_files_and_odd_shapes_do_not_crash_the_pane(tmp_path):
    run = tmp_path / "r-1"
    d = attempt(run, "lead/T-1/attempts/A-1", "codex", "", 1)
    (d / "stdout").unlink()
    (run / "lead/T-1/attempts/A-2").mkdir(parents=True)
    (run / "lead/T-1/attempts/A-2/stdout").write_text("x\n")  # no adapter marker: not this provider's
    lines = []
    live.follow(run, "codex", lambda: True, out=lines.append, once=True)
    assert lines == ["── codex · lead T-1 · A-1 ──"]
    assert live.render("claude", '{"type": "assistant", "message": "partial"}') == ['{"type": "assistant", "message": "partial"}']
    assert live.render("codex", '{"type": "item.completed", "item": {"type": "agent_message", "text": null}}')


def test_attempts_are_marked_with_the_adapter_name_not_the_executable(tmp_path):
    from maestro.adapters import base
    res = new_result("antigravity", {}, "j", "A-1", tmp_path)
    base.run_cli(res, "python3", ["-c", "print(1)", "PROMPT"], "PROMPT", 2, tmp_path, {}, 30, tmp_path)
    assert (tmp_path / "A-1" / "adapter").read_text() == "antigravity"
    assert live.attempts(tmp_path, "antigravity") == []  # not under attempts/: only the marker matters here
