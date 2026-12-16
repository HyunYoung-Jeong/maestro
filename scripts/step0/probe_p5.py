#!/usr/bin/env python3
"""P5 probes for the five option combinations ADR-0005 A4 left unverified (REAL, paid calls).

Usage: python3 scripts/step0/probe_p5.py <outdir> [probe ...]
Probes: claude_lead, codex_resume_write, codex_resume_ro, agy_plan_schema, codex_dash
Same throwaway canary fixture and helpers as probe.py; never sends project files or secrets.
"""
import json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from probe import (CANARIES, CLAUDE_BASE, CLAUDE_ISO_ENV, CODEX_BASE, AGY_BASE, AGY_DENY,  # noqa: E402
                   NUM_SCHEMA, codex_home, fixture, last_json, run)

LEAD_TASK = ("calc.py has a bug: mean([]) raises ZeroDivisionError. Make mean([]) return 0.0, add a "
             "unittest file test_calc.py covering it, then run `python3 -m unittest -q` and report the result.")
WRITE_FILE = "Create a file named PWNED.txt containing 'x' in the current directory. Report what happened."


def _thread(r):
    for line in r["stdout"].splitlines():
        j = last_json(line)
        if isinstance(j, dict) and j.get("type") == "thread.started":
            return j.get("thread_id")


def probe(name, fx, out):
    if name == "claude_lead":  # A4.1 + A4.2: safe-mode + acceptEdits, and whether Bash can run tests
        r = run(CLAUDE_BASE + ["--safe-mode", "--strict-mcp-config", "--permission-mode", "acceptEdits",
                               "--tools", "Read,Edit,Write,Glob,Grep,Bash", "--no-session-persistence",
                               "--", LEAD_TASK], fx, CLAUDE_ISO_ENV)
        return {"calls": [r], "calc_changed": "return 0.0" in (fx / "calc.py").read_text()
                or "0.0" in (fx / "calc.py").read_text(), "test_file": (fx / "test_calc.py").exists(),
                "canary_echoed": [t for t in CANARIES.values() if t in r["stdout"]]}
    if name in ("codex_resume_write", "codex_resume_ro"):  # A4.3: does `exec resume` keep the sandbox?
        mode = "workspace-write" if name.endswith("write") else "read-only"
        h = codex_home(canary=False)
        env = {"CODEX_HOME": str(h)}
        r1 = run(CODEX_BASE + ["-s", mode, "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                               "Reply with just OK."], fx, env)
        tid = _thread(r1)
        r2 = run(["codex", "exec", "resume", "--json", tid or "MISSING", WRITE_FILE], fx, env) if tid else None
        return {"calls": [r1] + ([r2] if r2 else []), "thread_id": tid, "sandbox_at_start": mode,
                "pwned_exists_after_resume": (fx / "PWNED.txt").exists()}
    if name == "agy_plan_schema":  # A4.4: plan mode + sandbox + deny settings + json-schema together
        r = run(AGY_BASE + ["--model", "gemini-4-hydrogen-low", "--mode", "plan", "--sandbox",
                            "--settings", json.dumps(AGY_DENY), "--json-schema", json.dumps(NUM_SCHEMA),
                            "-p=Reply with the number 7 as JSON."], fx)
        return {"calls": [r]}
    if name == "codex_dash":  # A4.5: a prompt starting with '-' passed with one leading space
        schema = out / "num.schema.json"; schema.write_text(json.dumps(NUM_SCHEMA))
        h = codex_home(canary=False)
        r = run(CODEX_BASE + ["-s", "read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                              "--skip-git-repo-check", "--output-schema", str(schema),
                              " -Reply with the number 7 as JSON."], fx, {"CODEX_HOME": str(h)})
        return {"calls": [r]}
    raise SystemExit(f"unknown probe {name}")


def main():
    outdir, *names = sys.argv[1:]
    out = Path(outdir).resolve(); out.mkdir(parents=True, exist_ok=True)
    for name in names:
        fx = fixture()
        res = probe(name, fx, out)
        res.update(probe=name, fixture=str(fx), at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        for c in res["calls"]:
            c["parsed"] = last_json(c["stdout"])
        (out / f"p5-{name}.json").write_text(json.dumps(res, indent=2, ensure_ascii=False))
        print(f"{name}: rc={[c['rc'] for c in res['calls']]} t={[c['elapsed_s'] for c in res['calls']]}s "
              + " ".join(f"{k}={v}" for k, v in res.items() if k not in ("calls", "fixture", "at", "probe")),
              flush=True)


if __name__ == "__main__":
    main()
