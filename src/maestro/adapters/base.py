"""Adapter contract shared by the fake and real CLI adapters.

Every adapter exposes plain functions:
    review(packet_dir, schema, role_cfg, budget, *, prompt, out_dir, job_id, attempt_id=None)
    implement(worktree, packet_dir, role_cfg, session=None, *, prompt, out_dir, job_id, budget, attempt_id=None)
Both return an InvocationResult. A failed call carries `failure` (one of FAILURES) and
`payload=None`; it is never turned into `{"findings": []}` (spec §4.3).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

import fastjsonschema

FAILURES = ("timeout", "nonzero_exit", "malformed_json", "schema_violation", "missing_result",
            "aborted", "missing_executable", "launch_failed", "adapter_error", "unconfigured",
            "unsupported_effort", "isolation_unavailable", "auth_required")
UNREPORTED = "unreported"
PGID_FILE = "pgid"   # in the attempt dir while the CLI may be running
# Effort flags each adapter accepts from config: flag name -> required value prefix. Shared by
# config validation (model_registry.real_status) and call time (resolve_model). agy: none.
EFFORT_FLAGS = {"claude": {"--effort": ""}, "codex": {"-c": "model_reasoning_effort="}, "antigravity": {}}
FINDINGS_SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "review-findings-v1.schema.json"


@dataclass(frozen=True)
class Budget:
    timeout_s: float
    max_usd: float | None = None  # Claude soft cap (ADR-0002 rule 2); runtime still enforces its own


@dataclass
class InvocationResult:
    job_id: str
    attempt_id: str
    adapter: str
    role: str
    argv: list[str]                  # as run, prompt replaced by a reference to prompt.txt
    cwd: str
    env_keys: list[str]              # names of env vars the adapter set, never values
    requested_model: str | None
    requested_effort: str | None
    observed_model: str = UNREPORTED
    observed_effort: str = UNREPORTED
    session_id: str | None = None
    exit_code: int | None = None
    started_at: str | None = None
    duration_s: float | None = None
    usage: dict | None = None
    usage_reason: str | None = "unmeasured"   # None once the CLI reported usage
    stdout_path: str | None = None
    stderr_path: str | None = None
    payload: dict | None = None      # parsed final result; None whenever failure is set
    failure: str | None = None       # one of FAILURES
    failure_detail: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.failure is None

    def fail(self, kind: str, detail: str) -> "InvocationResult":
        assert kind in FAILURES, kind
        self.failure, self.failure_detail, self.payload = kind, detail[:2000], None
        return self


class Refusal(Exception):
    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind, self.detail = kind, detail


def role_config(models_doc: dict, role: str) -> dict:
    """role_cfg for adapters: the resolved role plus its registry entry's effort_map."""
    from ..model_registry import resolve_roles
    cfg = dict(resolve_roles(models_doc)[role])
    cfg["role"] = role
    cfg["effort_map"] = models_doc["registry"][cfg["model_ref"]].get("effort_map")
    return cfg


def resolve_model(role_cfg: dict, adapter: str, allowed_flags: dict[str, str]) -> tuple[str, list[str]]:
    """Return (model_id, effort_flags) from config, or raise Refusal before anything is spawned.

    effort_map[effort] is `{model_id?, flags?}` (ADR-0001 C8) or the string "unsupported".
    `allowed_flags` maps each flag name the adapter accepts to a required value prefix, so
    config cannot smuggle unverified options into argv.
    """
    if role_cfg.get("adapter") != adapter:
        raise Refusal("unconfigured", f"role uses adapter {role_cfg.get('adapter')!r}, not {adapter!r}")
    effort = role_cfg.get("effort")
    if not role_cfg.get("model_id"):
        raise Refusal("unconfigured", f"model_id is null for {role_cfg.get('model_ref')!r}")
    entry = (role_cfg.get("effort_map") or {}).get(effort)
    if entry is None:
        raise Refusal("unconfigured", f"no effort_map entry for effort {effort!r}")
    if entry == "unsupported":
        raise Refusal("unsupported_effort", f"effort {effort!r} is unsupported for {role_cfg['model_ref']!r}")
    problem = effort_problem(adapter, effort, entry, allowed_flags)
    if problem:
        raise Refusal("unconfigured", problem)
    return entry.get("model_id") or role_cfg["model_id"], entry.get("flags") or []


def effort_problem(adapter: str, effort, entry, allowed_flags: dict[str, str] | None = None) -> str | None:
    """Why effort_map[effort] (not "unsupported") cannot drive a real call; None if it can."""
    allowed = EFFORT_FLAGS.get(adapter) if allowed_flags is None else allowed_flags
    if allowed is None:
        return f"unknown adapter {adapter!r}"
    if entry is None:
        return f"no effort_map entry for effort {effort!r}"
    if not isinstance(entry, dict):
        return f"effort_map[{effort!r}] must be a mapping or 'unsupported'"
    flags = entry.get("flags") or []
    if not flags and not entry.get("model_id"):
        return f"effort_map[{effort!r}] needs non-empty flags or a model_id"
    if (not isinstance(flags, list) or len(flags) % 2 or not all(isinstance(f, str) for f in flags)
            or any(flags[i] not in allowed or not flags[i + 1].startswith(allowed[flags[i]])
                   for i in range(0, len(flags), 2))):
        return f"effort_map[{effort!r}].flags {flags!r} not allowed for {adapter}"
    return None


@cache
def _validator(schema_path: str):
    return fastjsonschema.compile(json.loads(Path(schema_path).read_text("utf-8")))


def check_payload(res: InvocationResult, payload, schema: Path) -> InvocationResult:
    """Validate a parsed final payload; set it on success or record schema_violation."""
    try:
        _validator(str(Path(schema).resolve()))(payload)
    except fastjsonschema.JsonSchemaException as e:
        return res.fail("schema_violation", e.message)
    res.payload = payload
    return res


def new_result(adapter: str, role_cfg: dict, job_id: str, attempt_id: str | None, cwd: Path,
               requested_model: str | None = None) -> InvocationResult:
    return InvocationResult(job_id=job_id, attempt_id=attempt_id or f"A-{uuid.uuid4().hex[:12]}",
                            adapter=adapter, role=role_cfg.get("role", "?"), argv=[], cwd=str(cwd),
                            env_keys=[], requested_model=requested_model or role_cfg.get("model_id"),
                            requested_effort=role_cfg.get("effort"))


def run_cli(res: InvocationResult, name: str, args: list[str], prompt: str, prompt_index: int,
            cwd: Path, env: dict[str, str], timeout_s: float, out_dir: Path,
            wrap: list[str] | None = None, abort_on: dict[str, str] | None = None) -> str | None:
    """Spawn `name` (resolved on PATH now) with an argv array, stdin closed, in its own process
    group; `wrap` is an argv prefix (the reviewer sandbox, sandbox.wrapper). Fills argv/exit/
    timing/output paths on `res`. Returns stdout text, or None after recording a failure (missing_executable / timeout / nonzero_exit).
    `abort_on` {stderr text: failure kind}: once that text appears on stderr the group is killed at
    once and the kind recorded (agy waits 60 s for an interactive login nobody will complete)."""
    exe = shutil.which(name)
    if exe is None:
        res.fail("missing_executable", f"{name!r} not found on PATH")
        return None
    out = Path(out_dir) / res.attempt_id
    out.mkdir(parents=True, exist_ok=True)
    argv = [*(wrap or []), exe, *args]
    res.argv = list(argv)
    (out / "prompt.txt").write_text(prompt, "utf-8")
    (out / "adapter").write_text(res.adapter, "utf-8")  # lets `maestro tail` pick this provider's attempts
    res.argv[prompt_index + 1 + len(wrap or [])] = f"<prompt: {out / 'prompt.txt'}>"
    res.env_keys = sorted(env)
    res.stdout_path, res.stderr_path = str(out / "stdout"), str(out / "stderr")
    res.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # The CLI never learns where the runtime lives: no shell PWD/OLDPWD and no MAESTRO_* settings.
    base_env = {k: v for k, v in os.environ.items() if k not in ("PWD", "OLDPWD") and not k.startswith("MAESTRO_")}
    pgid_file = out / PGID_FILE
    t0 = time.monotonic()
    with open(res.stdout_path, "wb") as so, open(res.stderr_path, "wb") as se:
        # The launcher (a new session: pgid == pid) records the group with its leader's start time
        # before it execs the CLI, so no CLI code runs unrecorded and a restart can kill a group left
        # behind by a killed worker (kill_attempt_groups). Worker death alone does not kill the CLI.
        try:
            proc = subprocess.Popen([sys.executable, "-I", "-c", _LAUNCHER, str(pgid_file), _ps(),
                                     res.attempt_id, *argv], cwd=cwd, env={**base_env, **env},
                                    stdin=subprocess.DEVNULL, stdout=so, stderr=se, start_new_session=True)
        except OSError as e:
            res.duration_s = round(time.monotonic() - t0, 3)
            res.fail("launch_failed", f"{type(e).__name__}: {e}")
            return None
        aborted = None
        while True:
            try:
                res.exit_code = proc.wait(timeout=0.5 if abort_on else timeout_s)
                break
            except subprocess.TimeoutExpired:
                if abort_on:
                    err = Path(res.stderr_path).read_text("utf-8", errors="replace")
                    aborted = next((k for t, k in abort_on.items() if t in err), None)
                if aborted or time.monotonic() - t0 >= timeout_s:
                    _kill_group(proc.pid)
                    proc.wait()
                    break
        pgid_file.unlink(missing_ok=True)
    if res.exit_code == LAUNCH_EXIT:
        err = Path(res.stderr_path).read_text("utf-8", errors="replace")
        if err.startswith(LAUNCH_MARK):  # the CLI never started (no record, bad shebang, vanished binary...)
            res.duration_s = round(time.monotonic() - t0, 3)
            res.exit_code = None
            res.fail("launch_failed", err[len(LAUNCH_MARK):].strip()[-1000:])
            return None
    res.duration_s = round(time.monotonic() - t0, 3)
    if aborted:
        res.fail(aborted, Path(res.stderr_path).read_text("utf-8", errors="replace")[-300:].strip())
        return None
    if res.exit_code is None:
        res.fail("timeout", f"killed process group after {timeout_s}s")
        return None
    stdout = Path(res.stdout_path).read_text("utf-8", errors="replace")
    if res.exit_code != 0:
        res.fail("nonzero_exit", f"exit {res.exit_code}: "
                 + Path(res.stderr_path).read_text("utf-8", errors="replace")[-1000:])
        return stdout  # caller may still harvest session id / usage, failure stays set
    return stdout


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _ps() -> str:
    return shutil.which("ps", path=os.defpath) or "ps"  # the system ps, whatever PATH the CLI gets


def _start_time(pid: int) -> str | None:
    """The process's start time as `ps -o lstart=` prints it (None if it is gone)."""
    try:
        proc = subprocess.run([_ps(), "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    except OSError:
        return None
    return (proc.stdout.strip() or None) if proc.returncode == 0 else None


LAUNCH_EXIT, LAUNCH_MARK = 125, "maestro-launcher: "
# argv: record path, ps, attempt id, then the CLI argv (absolute executable). Stdlib only, run with -I.
_LAUNCHER = """
import json, os, subprocess, sys
rec, ps, attempt, argv = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
def fail(why):
    sys.stderr.write("maestro-launcher: " + why + "\\n"); sys.stderr.flush(); os._exit(125)
try:
    pid = os.getpid()
    start = subprocess.run([ps, "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    if not start:
        fail("could not read the leader start time")
    with open(rec + ".tmp", "w") as f:
        json.dump({"pgid": os.getpgid(0), "leader_start": start, "attempt_id": attempt}, f)
    os.replace(rec + ".tmp", rec)
except Exception as e:
    fail("could not record the process group: %s: %s" % (type(e).__name__, e))
try:
    os.execv(argv[0], argv)
except OSError as e:
    fail("%s: %s" % (type(e).__name__, e))
"""


def record_state(path: Path) -> str:
    """"alive" (the recorded leader still runs), "gone" (no such process, or not the recorded
    one) for a group record; "missing" without one."""
    try:
        rec = json.loads(Path(path).read_text())
        pgid, start = int(rec["pgid"]), rec["leader_start"]
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError, TypeError, KeyError):
        return "gone"
    return "alive" if start and _start_time(pgid) == start else "gone"


def kill_attempt_groups(attempts_dir: Path) -> list[int]:
    """Kill the CLI process group of every attempt under `attempts_dir` whose worker died while
    the CLI ran (its record is still there), only if the group leader is the same process (same
    start time as recorded); a stale record (reused pid, old format, unreadable) is just removed.
    Returns the groups signalled."""
    killed = []
    for f in sorted(Path(attempts_dir).glob(f"*/{PGID_FILE}")):
        try:
            rec = json.loads(f.read_text())
            pgid, start = int(rec["pgid"]), rec["leader_start"]
        except (OSError, ValueError, TypeError, KeyError):
            pgid, start = None, None
        if pgid and start and _start_time(pgid) == start:
            _kill_group(pgid)
            killed.append(pgid)
        f.unlink(missing_ok=True)
    return killed


def safe_positional(prompt: str) -> str:
    """For CLIs where `--` is unverified (codex): keep a prompt from parsing as a flag."""
    return " " + prompt if prompt.startswith("-") else prompt
