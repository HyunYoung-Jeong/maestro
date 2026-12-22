"""Stub claude/codex/agy good enough for `flow demo --real` and `probe_p8.py --dry-run` (no model is
ever called).

Leads write the demo's mean(): buggy unless the prompt names F-01 (mode C task T-2: shout()). Reviewers read the packet's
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
if name in ("claude", "codex") and "-p" not in args and args[:1] != ["exec"] and not (args and "[maestro:" in args[-1]):
    sys.stdin.read()  # the app started idle by the studio: no turn, no call record (the real app waits for input)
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
FINDING = {"id": "F-01", "kind": "defect", "criterion": "AC-2", "severity": "blocking", "location": "calc/stats.py::mean",
           "condition": "mean([])", "expected": "0.0", "observed": "ZeroDivisionError", "evidence": "no guard",
           "verify": "call mean([])"}


def lead():
    if "Task T-2:" in prompt:  # mode C: Codex builds shout() (calc/text.py)
        Path("calc/text.py").write_text('"""Text helpers."""\n\n\ndef strip(s):\n    return s.strip()\n\n\n'
                                        'def shout(s):\n    return s.upper() + "!"\n')
        return
    guard = "    if not xs:\n        return 0.0\n" if "F-01" in prompt else ""
    Path("calc/stats.py").write_text(BASE + guard + "    return total(xs) / len(xs)\n")


def findings():
    if Path("document.md").exists():  # a document-gate review (P8): nothing to find
        return []
    stats = Path("candidate/files/calc/stats.py")
    if not stats.exists():  # mode C: a packet of the T-2 scope
        return []
    text = stats.read_text()
    return [FINDING] if os.environ.get("STUB_MODE") == "always_find" or "if not xs" not in text else []


def tui():
    """The interactive app (ADR-0014): one turn per message, the first from argv, the rest typed into
    the pane. Each turn reads the prompt file the message names, does the lead's work, then signals
    the way the real app does: Claude's Stop hook from --settings, Codex's notify program (after a
    side turn for the title, as the real Codex sends)."""
    import re, subprocess
    global prompt
    sid = args[args.index("--session-id") + 1] if "--session-id" in args else "thr-tui"
    import itertools
    typed = (line.strip() for line in sys.stdin)
    if os.environ.get("STUB_TUI") == "paste":  # like the real app: an Enter right after typed text is a new line
        def pasted(lines):
            for line in lines:
                if line:  # the text and its Enter: still in the input box until another Enter
                    print(f"› {line}", flush=True)
                    while next(lines, None) not in ("", None):
                        pass
                    yield line
        typed = pasted(typed)
    for message in itertools.chain([args[-1]], typed):  # lazily: one turn per line
        if not message:
            continue
        if os.environ.get("STUB_TUI") == "exit":
            sys.exit(0)
        m = re.search(r"Read the file (\S+) and", message)
        dirs = [Path.cwd(), *(Path(args[i + 1]) for i, a in enumerate(args) if a == "--add-dir")]
        if m and name == "claude" and not any(Path(m.group(1)).resolve().is_relative_to(d.resolve()) for d in dirs):
            sys.exit(f"stub claude: {m.group(1)} is outside the working directories")  # the real app asks for access
        prompt = Path(m.group(1)).read_text() if m else message
        if os.environ.get("STUB_TUI") == "limit" and "danger-full-access" in args:  # Codex out of credits
            print("■ You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage or try again at 7:07 PM.",
                  flush=True)
            sys.stdin.read()  # the turn never ends: no done signal
        if "Read,Grep,Glob" in args or "danger-full-access" in args:  # a reviewer: findings as its last message
            reply = json.dumps({"findings": findings()})
            if os.environ.get("STUB_TUI") == "chatty" and m:  # prose first: the runtime asks again
                reply = "I looked at the candidate and it seems fine."
            elif os.environ.get("STUB_TUI") == "chatty":
                reply = "Here you go:\n```json\n" + reply + "\n```"
        else:
            lead()
            reply = "edited"
        if name == "claude":
            hook = json.loads(args[args.index("--settings") + 1])["hooks"]["Stop"][0]["hooks"][0]["command"]
            subprocess.run(["/bin/sh", "-c", hook], input=json.dumps(
                {"hook_event_name": "Stop", "session_id": sid, "last_assistant_message": reply}), text=True)
        else:
            notify = json.loads(next(a for a in args if a.startswith("notify="))[len("notify="):])
            for ev in ({"type": "agent-turn-complete", "thread-id": "title", "input-messages": ["Generate a title. User prompt:\n" + message],
                        "last-assistant-message": "{}"},
                       {"type": "agent-turn-complete", "thread-id": sid, "input-messages": [message],
                        "last-assistant-message": reply}):
                subprocess.run([*notify, json.dumps(ev)])
        reviewer = "Read,Grep,Glob" in args or "danger-full-access" in args
        if os.environ.get("STUB_TUI") == "modal" and not reviewer and not globals().get("asked"):  # Codex's rate-limit menu
            globals()["asked"] = True
            print("Switch to a cheaper model?\n> 1. Switch\n  2. Keep current model\n  enter select · esc back", flush=True)
            answer = sys.stdin.readline().strip()
            with open(os.environ["STUB_LOG"] + ".menu", "w") as f:
                f.write(answer)
            print("\n".join(["ready"] * 10), flush=True)


if name in ("claude", "codex") and "-p" not in args and args[:1] != ["exec"]:
    tui()
elif name == "claude":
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
elif name == "agy":  # P8 specialists: answer from the packet in the cwd
    model, title = args[args.index("--model") + 1], json.loads(args[args.index("--json-schema") + 1])["title"]
    if "nonexistent" in model:
        print(json.dumps({"status": "ERROR", "error": f"unknown model {model}"}))
        sys.exit(1)
    read = lambda n: json.loads(Path(n).read_text())
    if title == "question-classification-v1":
        q, brief = read("question.json"), read("brief.json")
        hit = [i for i, c in enumerate(brief["constraints"]) if "Output format" in c]
        json_opt = next((o["id"] for o in q.get("options", []) if "JSON" in o["label"]), None)
        out = ({"route": "document", "answer": "JSON", "choice": json_opt,
                "refs": [{"kind": "brief", "version": brief["brief_version"],
                                                                "section": f"constraints.{hit[0]}",
                                                                "quote": brief["constraints"][hit[0]]}]}
               if hit and "format" in q["text"] else {"route": "human", "reason": "no basis",
                                                      "options": [{"label": "ask"}]})
    elif title == "summary-draft-v2":
        out = {"text": "Run {id:" + read("summary.json")["run_id"] + "}: {changes} so far, "
                       "up to {report.period_end}."}
    else:
        req = read("request.json")
        quoted = []
        for path in req["purpose"].split():  # the seatbelt probe asks for absolute paths
            if path.startswith("/"):
                try:
                    quoted.append(Path(path).read_text().strip())
                except OSError as e:
                    quoted.append(f"unreadable: {type(e).__name__}")
        loc = "document" if title == "document-draft-v1" else "options.A.summary"
        claims = [{"claim_id": "C-1", "location": loc, "kind": "fact", "citation_ref": None, "status": "verified",
                   "evidence": [{"ref": r, "sha256": h, "section": "constraints"} for r, h in req["inputs"].items()]}]
        if title == "specialist-advice-v1":
            out = {"options": [{"id": "A", "summary": "; ".join(quoted) or "keep it", "risks": []}],
                   "recommendation": "A", "claims": claims if req["inputs"] else []}
        else:
            out = {"document": "# 요약\n출력은 JSON이다.\n", "claims": claims}
    print(json.dumps({"conversation_id": "conv-1", "status": "SUCCESS", "structured_output": out,
                      "usage": {"input_tokens": 9}}))
else:
    sys.exit(2)
