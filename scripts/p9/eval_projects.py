"""P9 evaluation: derive two projects from the template, bootstrap the pinned runtime and run one real
task in each through `./dev/flow drive` (REAL model calls; canary product code only).

  app    small app feature (notes store: search + delete), mode A: claude_lead -> codex_reviewer
  numexp small numerical experiment (Simpson's rule + convergence order), mode B: codex_lead -> claude_reviewer

Usage: python3 scripts/p9/eval_projects.py --template URL_OR_PATH --out DIR [--only app|numexp] [--prepare-only]
Each project is a fresh git repo under DIR/<name>; the summary (JSON) is printed and saved as DIR/<name>/eval.json.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

MODELS = """# Low-effort real models (the values measured in ADR-0006).
schema_version: 1
registry:
  sonnet:
    adapter: claude
    model_id: sonnet
    effort_map: {low: {flags: ["--effort", "low"]}}
  astra:
    adapter: codex
    model_id: gpt-6.3-astra
    effort_map: {low: {flags: ["-c", "model_reasoning_effort=low"]}}
roles:
  claude_lead: {model_ref: sonnet, effort: low, fallback: []}
  claude_reviewer: {model_ref: sonnet, effort: low, fallback: []}
  codex_lead: {model_ref: astra, effort: low, fallback: []}
  codex_reviewer: {model_ref: astra, effort: low, fallback: []}
policy:
  max_attempts_per_job: 1
  allow_unverified_effort: false
"""

CONFIG_TAIL = """
[checks.unit]
command = ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
"""

PROJECTS = {
    "app": {
        "mode": "claude_lead", "lead": "claude", "reviewer": "codex",
        "owned": ["notes/", "tests/"],
        "files": {
            "pyproject.toml": '[project]\nname = "notes-app"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
            "notes/__init__.py": "from .store import Notes\n",
            "notes/store.py": (
                '"""A tiny in-memory notes store."""\n\n\nclass Notes:\n    def __init__(self):\n'
                '        self._items = {}\n        self._next = 1\n\n    def add(self, text):\n'
                '        nid = self._next\n        self._next += 1\n        self._items[nid] = text\n'
                '        return nid\n\n    def get(self, nid):\n        return self._items[nid]\n\n'
                '    def all(self):\n        return sorted(self._items.items())\n'),
            "tests/__init__.py": "",
            "tests/test_store.py": (
                'import unittest\n\nfrom notes import Notes\n\n\nclass StoreTest(unittest.TestCase):\n'
                '    def test_add_and_get(self):\n        n = Notes()\n        i = n.add("buy milk")\n'
                '        self.assertEqual(n.get(i), "buy milk")\n        self.assertEqual(n.all(), [(i, "buy milk")])\n'),
        },
        "request": ("Add two operations to notes.Notes:\n"
                    "1. search(query): return the (id, text) pairs whose text contains query, ignoring case, "
                    "ordered by id. An empty query returns every note.\n"
                    "2. delete(nid): remove the note and return True; return False if there is no such note. "
                    "Ids are never reused after a delete.\nAdd unit tests for both.\n"),
        "goal": "Add case-insensitive search and delete to the notes store.",
        "acceptance": [
            ("AC-1", "notes 'Buy milk' and 'call Bob'", "search('MILK') is called", "it returns [(1, 'Buy milk')]"),
            ("AC-2", "any notes", "search('') is called", "it returns every note ordered by id"),
            ("AC-3", "a note with id 1", "delete(1) then delete(1) is called", "the first returns True, the second False"),
            ("AC-4", "notes 1 and 2 with note 2 deleted", "add() is called", "the new id is 3"),
        ],
        "constraints": ["Keep add(), get() and all() unchanged.", "Standard library only."],
    },
    "numexp": {
        "mode": "codex_lead", "lead": "codex", "reviewer": "claude",
        "owned": ["numexp/", "experiments/", "tests/", "results/"],
        "files": {
            "pyproject.toml": '[project]\nname = "numexp"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
            "numexp/__init__.py": "",
            "numexp/quad.py": (
                '"""Numerical quadrature."""\n\n\ndef trapezoid(f, a, b, n):\n'
                '    """Composite trapezoid rule with n panels."""\n    if n < 1:\n'
                '        raise ValueError("n must be >= 1")\n    h = (b - a) / n\n'
                '    return h * (0.5 * f(a) + sum(f(a + i * h) for i in range(1, n)) + 0.5 * f(b))\n'),
            "tests/__init__.py": "",
            "tests/test_quad.py": (
                'import math\nimport unittest\n\nfrom numexp.quad import trapezoid\n\n\n'
                'class QuadTest(unittest.TestCase):\n    def test_trapezoid_sin(self):\n'
                '        self.assertAlmostEqual(trapezoid(math.sin, 0, math.pi, 512), 2.0, places=4)\n'),
        },
        "request": ("Add simpson(f, a, b, n) to numexp/quad.py: the composite Simpson rule with n panels; n must be "
                    "even and >= 2, otherwise raise ValueError. Then add experiments/convergence.py: for "
                    "f = sin on [0, pi] (exact integral 2) and n = 4, 8, ..., 256, compute the absolute error of "
                    "trapezoid and simpson, estimate the observed order log2(e(n) / e(2n)) for each method, and "
                    "write results/convergence.json with the errors and orders. Add unit tests: simpson accuracy, "
                    "the ValueError cases, and that running the experiment gives a median observed order within "
                    "0.2 of 2 for trapezoid and of 4 for simpson.\n"),
        "goal": "Add Simpson's rule and a convergence-order experiment against the trapezoid rule.",
        "acceptance": [
            ("AC-1", "f = sin on [0, pi] with n = 64", "simpson is called", "the result is within 1e-7 of 2"),
            ("AC-2", "n odd or n < 2", "simpson is called", "it raises ValueError"),
            ("AC-3", "the experiment is run", "results/convergence.json is read",
             "it lists errors and observed orders per n for both methods"),
            ("AC-4", "the experiment results", "the median observed orders are taken",
             "trapezoid is within 0.2 of 2 and simpson within 0.2 of 4"),
        ],
        "constraints": ["Keep trapezoid() unchanged.", "Standard library only."],
    },
}


def sh(cmd, cwd, check=True, **kw):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, **kw)
    if check and p.returncode != 0:
        raise SystemExit(f"{cmd} failed ({p.returncode}): {p.stdout[-2000:]} {p.stderr[-2000:]}")
    return p


def flow(root, *args, check=True):
    p = sh(["./dev/flow", *args], root, check=False)
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise SystemExit(f"flow {args}: not JSON (exit {p.returncode}): {p.stdout[-2000:]} {p.stderr[-2000:]}")
    if check and p.returncode not in (0, 2):
        raise SystemExit(f"flow {args} exit {p.returncode}: {json.dumps(out)[:2000]}")
    return out


def build(name, spec, template, out):
    root = out / name
    sh(["git", "clone", "-q", template, str(root)], out)
    for rel, text in spec["files"].items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, "utf-8")
    (root / "orchestration" / "models.yaml").write_text(MODELS, "utf-8")
    cfg = root / "orchestration" / "config.toml"
    text = cfg.read_text("utf-8").replace('mode = "fake"', 'mode = "real"')
    text = text.replace("[review]\n", "[review]\nmax_real_calls = 6\nmax_usd = 0.5\ntimeout_seconds = 300\n", 1)
    cfg.write_text(text.rstrip() + "\n" + CONFIG_TAIL, "utf-8")
    sh(["git", "add", "-A"], root)
    sh(["git", "-c", "user.name=maestro-eval", "-c", "user.email=eval@example.invalid", "commit", "-q", "-m",
        f"{name}: product code and real model config"], root)
    return root


def submit(name, spec, root):
    req = root / ".maestro" / "eval-inputs" / "request.md"
    req.parent.mkdir(parents=True, exist_ok=True)
    req.write_text(spec["request"], "utf-8")
    run_id = flow(root, "new", "--topic", name)["run_id"]
    flow(root, "attach-request", run_id, "--file", str(req))
    brief = {"schema_version": 2, "run_id": run_id, "brief_version": 1, "source": "request.md",
             "context_ref": "context-v1.json", "decision_refs": [], "clarifications": [], "goal": spec["goal"],
             "acceptance": [{"id": i, "basis": [], "given": g, "when": w, "then": t} for i, g, w, t in spec["acceptance"]],
             "constraints": spec["constraints"], "delegated_decisions": ["internal function layout"],
             "open_questions": []}
    lead, rev = spec["lead"], spec["reviewer"]
    plan = {"schema_version": 3, "run_id": run_id, "brief_version": 1, "plan_version": 1, "mode": spec["mode"],
            "routing_ref": "routing-v1.json", "memory_ref": "memory-snapshot-v1.json",
            "review_policy_ref": "review-policy-v1.json", "context_defaults": {"lead": "L2"},
            "review_slots": [{"slot_id": "R-1", "scope_id": "T-1", "reviewer": rev, "mode": "independent",
                              "level": "L1", "required": True, "phases": ["initial"]}],
            "specialist_jobs": [], "reason": "One small change: one lead, the other provider reviews.",
            "contract_refs": [],
            "tasks": [{"task_id": "T-1", "owner": lead, "reviewer": rev, "controller": "headless",
                       "owned_paths": spec["owned"], "deliverable": spec["goal"],
                       "criteria": [a[0] for a in spec["acceptance"]]}],
            "integration": {"owner": lead, "owned_paths": [], "checks": ["unit"]},
            "budget": {"max_review_rounds": 2, "max_review_calls": 2}}
    for n, doc in (("brief.json", brief), ("plan.json", plan)):
        (req.parent / n).write_text(json.dumps(doc, indent=2), "utf-8")
    flow(root, "submit", run_id, "--brief", str(req.parent / "brief.json"), "--plan", str(req.parent / "plan.json"))
    return run_id


def main():
    ap = argparse.ArgumentParser(allow_abbrev=False)
    ap.add_argument("--template", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", choices=sorted(PROJECTS))
    ap.add_argument("--prepare-only", action="store_true", help="build, bootstrap, doctor and submit; no model calls")
    a = ap.parse_args()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    summary = {}
    for name, spec in PROJECTS.items():
        if a.only and name != a.only:
            continue
        root = build(name, spec, a.template, out)
        boot = sh(["./dev/bootstrap"], root, check=False)
        if boot.returncode != 0:
            raise SystemExit(f"{name}: bootstrap exit {boot.returncode}: {boot.stdout[-1500:]} {boot.stderr[-1500:]}")
        doc = flow(root, "doctor")
        run_id = submit(name, spec, root)
        res = {"project": str(root), "run_id": run_id, "runtime": doc.get("runtime"),
               "runtime_pin": doc.get("runtime_pin")}
        if not a.prepare_only:
            res["drive"] = flow(root, "drive", run_id)
            res["status"] = flow(root, "status", run_id)
            res["metrics"] = flow(root, "metrics", run_id)
            res["product_tests"] = sh(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                                      root / ".maestro" / "worktrees" / run_id / "T-1", check=False).returncode \
                if (root / ".maestro" / "worktrees" / run_id / "T-1").is_dir() else None
        (root / "eval.json").write_text(json.dumps(res, indent=2), "utf-8")
        summary[name] = res
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    sys.exit(main())
