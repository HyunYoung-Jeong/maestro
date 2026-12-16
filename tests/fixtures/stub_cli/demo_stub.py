"""Stub claude/codex/agy good enough for `flow demo --real` (no model is ever called).

Leads write the demo's mean(): buggy unless the prompt names F-01. Reviewers read the packet's
candidate file and report F-01 while the empty-list guard is missing (STUB_MODE=always_find: always).
Each call appends {"name", "argv" (prompt elided), "cwd", "env", "t"} to $STUB_LOG. A codex reviewer
under the OS sandbox may not write outside its CODEX_HOME: it emits the record as a `stub.log` event
instead (the adapter ignores unknown events) and the test reads it from the attempt's stdout.
"""
import json, os, sys, time
from pathlib import Path

name, args = os.environ['STUB_NAME'], sys.argv[1:]
if args == ["--version"]:
    print(f"{name} stub 0.0")
    sys.exit(0)
prompt = args[-1]
record = {"name": name, "argv": args[:-1] + ["<prompt>"], "cwd": os.getcwd(), "t": time.time(),
          "env": {k: os.environ.get(k) for k in ("CODEX_HOME", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "PWD", "OLDPWD")},
          "prompt_has_f01": "F-01" in prompt}
try:
    with open(os.environ["STUB_LOG"], "a") as f:
        f.write(json.dumps(record) + "\n")
except PermissionError:  # sandboxed: the write outside is denied
    record["log_write_denied"] = True
    print(json.dumps({"type": "stub.log", "record": record}))
BASE = '"""Small statistics helpers."""\n\n\ndef total(xs):\n    return sum(xs)\n\n\ndef mean(xs):\n'
FINDING = {"id": "F-01", "criterion": "AC-2", "severity": "blocking", "location": "calc/stats.py::mean",
           "condition": "mean([])", "expected": "0.0", "observed": "ZeroDivisionError", "evidence": "no guard",
           "verify": "call mean([])"}


def lead():
    guard = "    if not xs:\n        return 0.0\n" if "F-01" in prompt else ""
    Path("calc/stats.py").write_text(BASE + guard + "    return total(xs) / len(xs)\n")


def findings():
    text = Path("candidate/files/calc/stats.py").read_text()
    return [FINDING] if os.environ.get("STUB_MODE") == "always_find" or "if not xs" not in text else []


if name == "claude":
    doc = {"type": "result", "subtype": "success", "is_error": False, "session_id": "s-1", "result": "edited",
           "usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.01,
           "modelUsage": {"stub-sonnet": {"canonicalModel": "stub-sonnet-canonical"}}}
    if "--json-schema" in args:
        doc["structured_output"] = {"findings": findings()}
    else:
        lead()
    print(json.dumps(doc))
elif name == "codex":
    review = "--output-schema" in args
    if not review:
        lead()
    text = json.dumps({"findings": findings()}) if review else "edited calc/stats.py"
    for ev in ({"type": "thread.started", "thread_id": "thr-1"}, {"type": "turn.started"},
               {"type": "item.completed", "item": {"type": "agent_message", "text": text, "phase": "final_answer"}},
               {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}):
        print(json.dumps(ev))
else:
    sys.exit(2)
