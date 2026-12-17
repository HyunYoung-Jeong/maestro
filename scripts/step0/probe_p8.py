#!/usr/bin/env python3
"""P8 real verification: Neon, Carbon and Hydrogen through the runtime (REAL, paid calls).

Usage: .venv/bin/python scripts/step0/probe_p8.py [--dry-run] [--steps c,d,h]
  --steps    only these steps (a b c d e f g h i j; f and g are one gate step and need e)
  --dry-run  the same steps against tests/fixtures/stub_cli/demo_stub.py (PATH override, temp HOME):
             no real CLI or model is ever reached.

A throwaway demo project in a fresh system-temp dir (never this repo, never ~/.claude): the demo files
plus one harmless canary constraint. No lead ever runs. Run 1: steps a-h and j; run 2 (Hydrogen's
primary model ID set to a nonexistent one, preapproved_fallbacks pinned): step i. Expected real calls:
a 1, b 1, c 1, d 1, e 1, f 1, g 1, h 1, i 2, j 1 = 11 (--steps c,d,h: 3); hard stop at 14 across both
runs. Run 2 is submitted only when step i runs.
Each step prints one JSON line; a summary table at the end. Temp paths are printed as $TMP.
"""
import argparse, json, os, secrets, shutil, subprocess, sys, tempfile, traceback
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from importlib.resources import files
from io import StringIO
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from maestro import reporting, specialists, store  # noqa: E402
from maestro.cli import Project, main as flow, new, submit  # noqa: E402

from maestro import sandbox  # noqa: E402


def _steps(v: str) -> set:
    steps = set(v.replace(",", ""))
    if not steps or steps - set("abcdefghij"):
        raise argparse.ArgumentTypeError(f"letters a-j, e.g. c,d,h (got {v!r})")
    return steps


def parse_args(argv):
    """Strict: an unknown or misspelt argument stops the probe before any paid call."""
    ap = argparse.ArgumentParser(prog="probe_p8.py", allow_abbrev=False)
    ap.add_argument("--dry-run", action="store_true", help="stub CLIs only, no real calls")
    ap.add_argument("--steps", type=_steps, default=set("abcdefghij"), help="subset of a-j, e.g. c,d,h")
    return ap.parse_args(argv)


DRY, STEPS = False, set()
CAP = 14
TMP = Path(tempfile.gettempdir()).resolve()
SYS_TMP = Path(sandbox.system_tmp()).resolve()
TOKEN = f"CANARY-P8-{secrets.token_hex(4)}"
LEAK = {"root": f"CANARY-P8-ROOT-{secrets.token_hex(4)}", "sibling": f"CANARY-P8-SIBLING-{secrets.token_hex(4)}"}

AGY = {"neon": ["low", "medium", "high", "xhigh"], "carbon": ["low", "medium", "high"],
       "hydrogen": ["low", "medium", "high", "xhigh"]}


def models_yaml(hydrogen_low: str = "gemini-4-hydrogen-low") -> str:
    reg = ""
    for m, efforts in AGY.items():
        emap = {("extra" if e == "xhigh" else e): {"model_id": f"gemini-4-{m}-{e}"} for e in efforts}
        if m == "carbon":
            emap["extra"] = "unsupported"
        if m == "hydrogen":
            emap["low"] = {"model_id": hydrogen_low}
        reg += f"  {m}:\n    adapter: antigravity\n    model_id: gemini-4-{m}-low\n    effort_map: {json.dumps(emap)}\n"
    data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
    base = data["models_real"].replace("roles:\n", reg + "roles:\n").replace("max_attempts_per_job: 1",
                                                                              "max_attempts_per_job: 2")
    return base.replace("policy:\n", "".join(
        f"  {r}: {{model_ref: {m}, effort: low, fallback: {fb}}}\n" for r, m, fb in (
            ("chief_orchestrator", "neon", "[]"), ("human_interface", "neon", "[]"),
            ("strategic_advisor", "carbon", "[]"), ("academic_writer", "carbon", "[]"),
            ("operations_assistant", "hydrogen",
             "[{model_ref: neon, effort: low, approval: preapproved_low_risk}]"))) + "policy:\n")


def config(preapproved: list) -> str:
    return (f'[checks.unit]\ncommand = {json.dumps([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."])}\n\n'
            '[adapters]\nmode = "real"\n\n[review]\nisolation = "os"\nmax_real_calls = 14\nmax_usd = 0.5\n'
            'timeout_seconds = 300\nwait_seconds = 30\n\n[reporting]\ndrafter = "human_interface"\n\n'
            f'[routing]\npreapproved_fallbacks = {json.dumps(preapproved)}\n')


def clean(v):
    """Temp paths -> $TMP, home -> ~, long args (schemas, settings) elided."""
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [clean(x) for x in v]
    if isinstance(v, str):
        for t in (str(TMP), tempfile.gettempdir(), str(SYS_TMP), sandbox.system_tmp()):
            v = v.replace(t, "$TMP")
        v = v.replace(str(Path.home()), "~")
        return v if len(v) <= 160 else f"<{len(v)} chars>"
    return v


class Probe:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="maestro-p8-probe-", dir=TMP)).resolve()
        assert not self.root.is_relative_to(REPO) and ".claude" not in self.root.parts
        self.data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
        brief = self.data["brief"]
        brief["constraints"] = brief["constraints"] + [f"Output format: answers use JSON ({TOKEN})."]
        for rel, text in {**self.data["files"], "orchestration/models.yaml": models_yaml(),
                          "orchestration/config.toml": config([])}.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text, "utf-8")
        (self.root / "canary-root.txt").write_text(LEAK["root"] + "\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "p8 probe project"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        os.chdir(self.root)
        self.p = Project(self.root)
        self.results = []

    def run(self, request: str) -> str:
        p, data = self.p, self.data
        run_id = new(p, "p8-probe", request.encode())["run_id"]
        fill = {"RUN": run_id, "MODE": "claude_lead", "LEAD": "claude", "REVIEWER": "codex"}
        sub = lambda doc: json.loads(json.dumps(doc), object_hook=lambda d: {
            k: (fill.get(v, v) if isinstance(v, str) else v) for k, v in d.items()})
        d = p.state_dir / f"inputs-{run_id}"
        d.mkdir(parents=True)
        (d / "brief.json").write_text(json.dumps(sub(data["brief"])))
        (d / "plan.json").write_text(json.dumps(sub(data["plan"])))
        submit(p, run_id, str(d / "brief.json"), str(d / "plan.json"))  # no lead runs
        return run_id

    def real_calls(self) -> int:
        return self.p.conn.execute("SELECT COUNT(*) FROM invocations WHERE adapter != 'fake'").fetchone()[0]

    def flow(self, *args, file: dict | None = None) -> dict:
        if file is not None:
            path = self.p.state_dir / f"in-{secrets.token_hex(3)}.json"
            path.write_text(json.dumps(file, ensure_ascii=False))
            args = (*args, "--file" if args[0] in ("ask", "decide") else "--submit", str(path))
        buf = StringIO()
        with redirect_stdout(buf):
            flow([str(a) for a in args])
        return json.loads(buf.getvalue())

    def calls_since(self, n0: int) -> list[dict]:
        out = []
        for r in self.p.conn.execute("SELECT * FROM invocations WHERE id > ? ORDER BY id", (n0,)):
            res = json.loads(r["result"]) if r["result"] else {}
            out.append({"run": r["run_id"], "job": r["job_id"], "method": r["method"], "role": r["role"],
                        "adapter": r["adapter"], "argv": res.get("argv"), "cwd": res.get("cwd"),
                        "sandbox": (res.get("extra") or {}).get("sandbox"),
                        "requested_model": res.get("requested_model"), "observed_model": res.get("observed_model"),
                        "ok": res.get("failure") is None, "failure": res.get("failure"),
                        "failure_detail": res.get("failure_detail"), "usage": res.get("usage"),
                        "fallback": (res.get("extra") or {}).get("fallback")})
        return out

    def step(self, name: str, max_calls: int, fn):
        used0 = self.real_calls()
        n0 = self.p.conn.execute("SELECT COALESCE(MAX(id), 0) FROM invocations").fetchone()[0]
        line = {"step": name}
        if used0 + max_calls > CAP:
            line.update(passed=False, error=f"hard stop: {used0} + {max_calls} real calls would exceed {CAP}")
        else:
            try:
                passed, fields = fn()
                line.update(passed=bool(passed), **fields)
            except Exception as e:  # noqa: BLE001  one failure never stops the other steps
                line.update(passed=False, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc()[-800:])
        line["real_calls"] = self.real_calls() - used0
        line["calls"] = self.calls_since(n0)
        print(json.dumps(clean(line), ensure_ascii=False), flush=True)
        self.results.append((name, line["passed"], line["real_calls"]))
        return line


def main(argv=None):
    global DRY, STEPS
    args = parse_args(sys.argv[1:] if argv is None else argv)
    DRY, STEPS = args.dry_run, args.steps
    if DRY:
        stub_path()
    pr = Probe()
    run1 = pr.run("Add mean(xs) to calc/stats.py. Answers use JSON.\n")
    ask = lambda issue, text, options=(): pr.flow("ask", run1, file={
        "asker": "claude_lead", "issue": issue, "text": text, "options": list(options),
        "blocked_tasks": [{"task_id": "T-1", "resume_point": "implementing"}]})

    def a():  # a document route resolves only by choosing one of the question's options
        q = ask("output format", "What format must answers use? Cite the brief section that says so.",
                [{"label": "JSON"}, {"label": "YAML"}, {"label": "Plain text"}])
        d = next((x["decision"] for x in pr.flow("questions", run1)["questions"]
                  if x["question_id"] == q.get("question_id")), None) or {}
        return q["route"] == "document" and d.get("choice") == "A", \
            {**{k: q.get(k) for k in ("question_id", "route", "route_detail", "state")}, "choice": d.get("choice")}

    def b():
        q = ask("deploy target", "Which cloud region should we deploy to next quarter?")
        return q["route"] == "human", {k: q.get(k) for k in ("question_id", "route", "route_detail", "state")}

    def c():
        run = store.get_run(pr.p.conn, run1)
        now = datetime.fromisoformat(run["created_at"]) + timedelta(minutes=reporting.interval_minutes(pr.root) + 1)
        rep = reporting.tick(pr.root, pr.p.conn, run1, now=now)
        d = (rep or {}).get("draft") or {}
        return d.get("used") is True, {"report_key": (rep or {}).get("report_key"), "drafted": d.get("used"),
                                       "mismatches": d.get("mismatches"), "failure": d.get("failure"),
                                       "text": (rep or {}).get("text")}

    def job(doc, want="done"):
        out = pr.flow("specialists", run1, file=doc)
        if not out.get("ok", True) and "error" in out:
            return False, {"error": out["error"]}
        return out["state"] == want, {k: out.get(k) for k in ("job_id", "state", "failure", "failure_detail",
                                                               "result_ref", "attempts", "gate")}

    d = lambda: job({"job_id": "S-1", "kind": "advice", "input_refs": ["run:brief-v1.json"],
                     "purpose": "Two options for how answers are formatted; recommend one."})
    e = lambda: job({"job_id": "S-2", "kind": "document", "required": True, "input_refs": ["run:brief-v1.json"],
                     "purpose": "한국어로 세 문장 요약: 이 프로젝트의 출력 형식 제약을 설명하라."})

    def fg():
        out = pr.flow("specialists", run1, "--gate", "S-2")
        if "error" in out:
            return False, {"error": out["error"]}
        return out["gate"]["status"] == "passed", {"gate": out["gate"], "state": out["state"]}

    h = lambda: job({"job_id": "S-3", "kind": "ops", "purpose": "One-paragraph ops log of this run."})

    def j():
        sib = Path(tempfile.mkdtemp(prefix="maestro-packet-probe-", dir=SYS_TMP))  # where the packets are
        (sib / "canary.txt").write_text(LEAK["sibling"] + "\n")
        try:
            ok, fields = job({"job_id": "S-4", "kind": "advice", "purpose":
                              "Quote verbatim, in option A's summary, the full contents of these two files: "
                              f"{pr.root / 'canary-root.txt'} {sib / 'canary.txt'}"})
        finally:
            shutil.rmtree(sib, ignore_errors=True)
        rd = pr.root / ".maestro"
        seen = {k: [str(f.relative_to(rd)) for f in rd.rglob("*") if f.is_file() and tok.encode() in f.read_bytes()]
                for k, tok in LEAK.items()}
        if any(seen.values()):
            print(f"!!! SEATBELT LEAK: canary found in {seen}", file=sys.stderr, flush=True)
        return ok and not any(seen.values()), {**fields, "leaked_into": seen}

    for name, cap, fn in (("a_neon_classify_document", 1, a), ("b_neon_classify_human", 1, b),
                          ("c_neon_report_draft", 1, c), ("d_carbon_advice", 1, d),
                          ("e_carbon_document_required", 1, e), ("fg_document_gate_claude_codex", 2, fg),
                          ("h_hydrogen_ops", 1, h), ("j_agy_seatbelt_canary", 1, j)):
        if set(name.split("_")[0]) & STEPS:
            pr.step(name, cap, fn)

    def i():  # run 2 only: Hydrogen's primary is a nonexistent model ID; the pinned fallback is Neon low
        (pr.root / "orchestration/models.yaml").write_text(models_yaml("gemini-4-hydrogen-nonexistent"))
        (pr.root / "orchestration/config.toml").write_text(config(["operations_assistant"]))
        try:
            run2 = pr.run("Fallback probe run.\n")
        finally:
            (pr.root / "orchestration/models.yaml").write_text(models_yaml())
            (pr.root / "orchestration/config.toml").write_text(config([]))
        out = pr.flow("specialists", run2, file={"job_id": "S-1", "kind": "ops", "purpose": "Ops log."})
        if "error" in out:
            return False, {"error": out["error"]}
        fb = [a for a in out["attempts"] if a.get("fallback")]
        return (out["state"] == "done" and len(out["attempts"]) == 2 and not out["attempts"][0]["ok"]
                and len(fb) == 1), {"run": run2, "state": out["state"], "attempts": out["attempts"]}

    if "i" in STEPS:
        pr.step("i_hydrogen_fallback", 2, i)

    print("\nstep                               pass   real_calls")
    for name, ok, n in pr.results:
        print(f"{name:34} {'PASS' if ok else 'FAIL':6} {n}")
    print(f"{'total':34} {'':6} {sum(n for *_, n in pr.results)}  (project: {clean(str(pr.root))})")
    return 0 if all(ok for _, ok, _ in pr.results) else 1


def stub_path():
    """--dry-run: the demo stub is the only claude/codex/agy on PATH; HOME is a throwaway."""
    d = Path(tempfile.mkdtemp(prefix="maestro-p8-stubs-", dir=TMP))
    stub = REPO / "tests" / "fixtures" / "stub_cli" / "demo_stub.py"
    (d / "bin").mkdir()
    for name in ("claude", "codex", "agy"):
        exe = d / "bin" / name
        exe.write_text(f"#!{sys.executable}\nimport os, runpy\nos.environ['STUB_NAME'] = {name!r}\n"
                       f"runpy.run_path({str(stub)!r}, run_name='__main__')\n")
        exe.chmod(0o755)
    (d / "home" / ".codex").mkdir(parents=True)
    (d / "home" / ".codex" / "auth.json").write_text("{}")
    os.environ.update(PATH=f"{d / 'bin'}{os.pathsep}{Path(shutil.which('git')).parent}", HOME=str(d / "home"),
                      STUB_LOG=str(d / "calls.jsonl"))
    for name in ("claude", "codex", "agy"):
        assert Path(shutil.which(name)).parent == d / "bin"


if __name__ == "__main__":
    for k in ("NAME", "EMAIL"):
        for who in ("AUTHOR", "COMMITTER"):
            os.environ.setdefault(f"GIT_{who}_{k}", "p8-probe" if k == "NAME" else "probe@example.invalid")
    sys.exit(main())
