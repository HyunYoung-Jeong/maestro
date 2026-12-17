"""Stub for claude/codex/agy. Records how it was invoked, then plays a canned scenario.

STUB_RECORD: path to write {"name", "argv", "cwd", "env", "stdin_devnull", "stdin", "codex_home"}.
STUB_SCENARIO: JSON file {"stdout": str, "stderr": str, "rc": int, "sleep": float, "child": bool,
"stderr_first": bool (write stderr before sleeping, like a CLI that prompts then waits)}.
"""
import json, os, subprocess, sys, time

name = os.path.basename(sys.argv[0])
sc = json.load(open(os.environ["STUB_SCENARIO"])) if os.environ.get("STUB_SCENARIO") else {}
home = os.environ.get("CODEX_HOME")
rec = {
    "name": name, "argv": sys.argv[1:], "cwd": os.getcwd(),
    "env": {k: os.environ.get(k) for k in ("CODEX_HOME", "CLAUDE_CODE_DISABLE_AUTO_MEMORY")},
    "stdin_devnull": os.path.samestat(os.fstat(0), os.stat(os.devnull)),
    "stdin": sys.stdin.read(),
    "codex_home": home and {e: {"link": os.path.islink(os.path.join(home, e)),
                                "target": os.path.realpath(os.path.join(home, e))}
                            for e in os.listdir(home)},
}
if sc.get("child"):
    rec["child_pid"] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid
with open(os.environ["STUB_RECORD"], "w") as f:
    json.dump(rec, f)
if sc.get("stderr_first"):
    sys.stderr.write(sc.get("stderr", "")); sys.stderr.flush()
time.sleep(sc.get("sleep", 0))
sys.stdout.write(sc.get("stdout", ""))
if not sc.get("stderr_first"):
    sys.stderr.write(sc.get("stderr", ""))
sys.exit(sc.get("rc", 0))
