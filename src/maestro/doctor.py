"""`flow doctor`: an offline environment report. Only version checks (`git --version`,
`<cli> --version` for CLIs found on PATH) and read-only local git queries; no model calls."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import MaestroError
from . import context as ctx
from . import install, memory_bridge, review_routing, reviews, sandbox, spec, store
from . import model_registry as mr
from .adapters import FINDINGS_SCHEMA
from .adapters.base import _validator

CLIS = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
# (capability, enforced | unavailable | unverified, evidence). Static: changes only with a new probe/ADR.
CAPABILITIES = (
    ("claude reviewer: read-only (Read,Grep,Glob, dontAsk)", "enforced", "ADR-0002"),
    ("claude: global/project instructions blocked (--safe-mode, auto-memory off)", "enforced", "ADR-0002"),
    ("claude lead: edits under --safe-mode + acceptEdits", "enforced", "ADR-0006"),
    ("claude lead: run tests with Bash", "unavailable", "ADR-0006: denied in -p mode; runtime runs checks"),
    ("claude: --max-budget-usd as a hard cap", "unavailable", "ADR-0002 rule 2: soft; runtime caps real calls"),
    ("codex reviewer: read-only sandbox (-s read-only)", "enforced",
     "ADR-0002; but it reads outside its cwd: under OS isolation the outer seatbelt is the boundary"),
    ("reviewer/specialist OS isolation: the project, the run dir, other packets and credential folders "
     "denied (sandbox-exec)", "enforced",
     "ADR-0008, ADR-0017; real runs under it (TEST_RESULTS). The network and the rest of the home dir stay "
     "reachable"),
    ("claude/codex reviewers: the other provider's settings denied; headless codex reads only auth.json of "
     "~/.codex", "enforced", "ADR-0017"),
    ("interactive codex reviewer: ~/.codex writable except what later sessions load or run (a denylist)",
     "enforced", "ADR-0017 (codex-cli 0.177.4 probes); the rest of ~/.codex stays readable and writable"),
    ("agy: reads anywhere without OS isolation", "unavailable",
     "P8 probe (agy 1.5.32): project and sibling canaries leaked; specialists run under the seatbelt"),
    ("headless codex: ~/.codex/AGENTS.md blocked by a temp CODEX_HOME", "enforced", "ADR-0002 rule 4"),
    ("codex: project AGENTS.md blocked", "unavailable", "ADR-0002/0006: always loaded; reviewers run in packet dirs"),
    ("codex lead resume (exec resume) for writing", "unavailable", "ADR-0006: resumed threads run read-only"),
    ("codex lead: fresh exec -s workspace-write per round", "enforced", "ADR-0006"),
    ("agy read-only structured output (plan mode, sandbox, deny settings)", "enforced", "ADR-0006"),
    ("Neon/Carbon/Hydrogen specialist calls through the runtime at effort low", "enforced",
     "P8 real calls (TEST_RESULTS); above effort low unverified"),
    ("observed model reported", "unverified", "ADR-0002: claude only; codex/agy unreported"),
    ("network denied as a sandbox property", "unverified", "ADR-0002"),
    ("subagent/worker event observation", "unverified", "ADR-0002"),
    ("interactive controllers: claude/codex leads and reviews in the studio's app panes", "enforced",
     "ADR-0014: end of turn from Claude's Stop hook / Codex's notify; agy runs only as the conductor"),
    ("interactive fix round typed into the same live app session", "unverified", "ADR-0014: stub-tested only"),
    ("background completion notification", "unverified", "ADR-0002"),
    ("Agent Teams panes", "unverified", "ADR-0002"),
    ("Slack question round trip (Socket Mode)", "enforced", "ADR-0011; disconnect/redelivery unverified"),
    ("`<cli> --version` (used by this report)", "unverified", "not measured in ADR-0002"),
)


def _run(argv) -> dict:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    out = (p.stdout or p.stderr).strip().splitlines()
    return {"ok": p.returncode == 0, "output": out[0] if out else "", "exit_code": p.returncode}


def _check(fn) -> dict:
    try:
        return {"status": "ok", **(fn() or {})}
    except (MaestroError, OSError, ValueError) as e:
        return {"status": "error", "error": str(e)}


def _fts5_trigram() -> bool:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        db.close()


def _schemas() -> dict:
    names = ["brief-v2.schema.json", "plan-v3.schema.json"]
    for n in names:
        spec._validator(n)
    ours = [FINDINGS_SCHEMA, review_routing.FINDINGS_SCHEMA, review_routing.VERDICTS_SCHEMA]
    for s in ours:
        _validator(str(s))
    return {"compiled": [*names, *(s.name for s in ours)]}


def agy_auth() -> dict:
    """`agy usage` (no model call): signed in when it prints quota rows. A lapsed sign-in makes agy
    print a login prompt and wait, so it is stopped after 20 s or at the prompt, whichever is first."""
    path = shutil.which(CLIS["antigravity"])
    if not path:
        return {"signed_in": False, "error": "agy not found on PATH"}
    try:
        p = subprocess.Popen([path, "usage"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, start_new_session=True)
        out, _ = p.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out, _ = p.communicate()
    except OSError as e:
        return {"signed_in": False, "error": f"{type(e).__name__}: {e}"}
    if "Authentication required" in out:
        return {"signed_in": False, "error": "agy is not signed in: run `agy login`"}
    quota = [{"models": r[0], "limit": r[1], "remaining": r[2], "resets": r[3] if len(r) > 3 else ""}
             for r in (line.split("\t") for line in out.splitlines()) if len(r) >= 3 and "Remaining" in r[1]]
    if p.returncode == 0 and quota:
        return {"signed_in": True, "quota": quota}
    return {"signed_in": None, "error": f"could not tell (exit {p.returncode}): {out.strip()[-300:]}"}


def report(cwd: Path, auth: bool = False) -> dict:
    out = {"runtime": store.runtime_origin(), "python": {"version": sys.version.split()[0],
                                                          "executable": sys.executable},
           "git": _run(["git", "--version"]),
           "sqlite": {"version": sqlite3.sqlite_version, "fts5_trigram": _fts5_trigram()},
           "dev_override": store.runtime_origin()["dev_override"],
           "clis": {}, "capabilities": [{"capability": c, "status": s, "evidence": e} for c, s, e in CAPABILITIES]}
    for adapter, name in CLIS.items():
        path = shutil.which(name)
        out["clis"][adapter] = {"path": path, **(_run([path, "--version"]) if path else {"ok": False})}
    out["schemas"] = _check(_schemas)
    if auth:  # opt-in: contacts the agy service (no model call)
        out["agy_auth"] = agy_auth()
    out["sandbox_exec"] = sandbox.doctor()  # reviewer OS isolation (ADR-0008); runs /usr/bin/true only
    try:
        root = ctx.project_root(cwd)
    except MaestroError as e:
        out["project"] = {"status": "error", "error": str(e)}
        return out
    out["project"] = {"root": str(root), "status": "ok"}
    out["runtime_pin"] = install.check_pin(root, out["runtime"])  # wrong pin/version/schema combination
    out["config"] = _check(lambda: {"adapters_mode": reviews.adapter_mode(root),
                                    "max_real_calls": reviews.config(root).get("review", {}).get(
                                        "max_real_calls", reviews.DEFAULT_MAX_REAL_CALLS),
                                    "checks": sorted(mr.registered_checks(root))})
    out["memory_policy"] = _check(lambda: {"provider": memory_bridge.load_policy(root)["provider"]})
    out["models"] = _check(lambda: {"roles": {
        role: {k: r[k] for k in ("adapter", "model_ref", "model_id", "effort", "real_status")}
        for role, r in mr.resolve_roles(mr.load_models(root)).items()}})
    return out
