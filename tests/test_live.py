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
    os.utime(d / "prompt.txt", (mtime, mtime))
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
