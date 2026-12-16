"""Codex adapter (`codex exec --json`), options as verified in ADR-0002 / scripts/step0.

Not used: `--` before the prompt and `-s` on `exec resume` (unverified); `-o` (verified in
ADR-0006, but not needed: the final answer is read from the `--json` event stream).
Leads never `exec resume` (ADR-0006: a resumed thread runs read-only); every lead round is a
fresh `exec -s workspace-write` whose prompt carries the packet and the previous findings.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import base
from .. import sandbox as sb
from .base import (Budget, InvocationResult, Refusal, check_payload, new_result, resolve_model,
                   run_cli, safe_positional)

NAME = "codex"
EFFORT_FLAGS = base.EFFORT_FLAGS[NAME]
# Rule 4 + baseline.py reviewer argv.
REVIEW_ISO = ["-s", "read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules",
              "--skip-git-repo-check"]
# Under the outer seatbelt profile Codex's own sandbox cannot start (sandbox_apply: Operation not
# permitted), so it runs unsandboxed inside the outer one, which denies reads outside the packet
# and every write but its CODEX_HOME (ADR-0008 probes).
REVIEW_ISO_OUTER = ["-s", "danger-full-access", *REVIEW_ISO[2:]]


LEAD_ISO = ["-s", "workspace-write", "--ignore-user-config", "--ignore-rules"]


def _auth_json() -> Path:
    return Path.home() / ".codex" / "auth.json"


def _home_parent() -> str:
    """The system temp dir, whatever TMPDIR says (TMPDIR may point into the project)."""
    try:
        d = os.confstr("CS_DARWIN_USER_TEMP_DIR") if sys.platform == "darwin" else None
    except (ValueError, OSError):
        d = None
    return d or "/tmp"


@contextmanager
def _isolated_home(deny=()):
    """Fresh CODEX_HOME holding only a symlink to auth.json: ~/.codex/AGENTS.md is not loaded.
    It must lie outside every `deny` path (the reviewer sandbox could not write it there)."""
    parent = os.path.realpath(_home_parent())
    for d in map(os.path.realpath, deny):
        if os.path.commonpath([parent, d]) == d:
            raise sb.Unavailable(f"the temp dir {parent} for CODEX_HOME is inside the denied {d}")
    with tempfile.TemporaryDirectory(prefix="maestro-codexhome-", dir=parent) as home:
        (Path(home) / "auth.json").symlink_to(_auth_json())
        yield {"CODEX_HOME": home}


def _parse(res: InvocationResult, stdout: str | None) -> str | None:
    if stdout is None:
        return None
    try:
        return _events(res, stdout)
    except Exception as e:  # noqa: BLE001 - odd nesting (item: [1], ...) is malformed output
        if not res.failure:
            res.fail("malformed_json", f"unparseable event stream: {type(e).__name__}: {e}")
        return None


def _events(res: InvocationResult, stdout: str) -> str | None:
    """Read the event stream: thread id, usage, and the final answer of the last completed turn
    (an agent_message with phase final_answer; commentary messages never count)."""
    final = turn_final = None
    completed = errored = started = False
    for n, line in enumerate(stdout.splitlines(), 1):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            if not res.failure:
                res.fail("malformed_json", f"event line {n} is not JSON")
            return None
        if not isinstance(ev, dict):
            raise TypeError(f"event line {n} is {type(ev).__name__}, not an object")
        kind = ev.get("type")
        if kind == "thread.started":
            res.session_id = ev.get("thread_id") or res.session_id
        elif kind == "turn.started":  # only the last turn counts: an earlier completed one never does
            final, turn_final, completed, started = None, None, False, True
        elif kind == "turn.completed":
            completed, final = True, turn_final
            if isinstance(ev.get("usage"), dict):
                res.usage, res.usage_reason = {"tokens": ev["usage"]}, None
        elif kind in ("turn.failed", "error"):
            errored = True
            res.extra.setdefault("errors", []).append(ev)
        elif kind == "item.completed":
            item = ev.get("item")
            if not isinstance(item, dict):
                raise TypeError(f"event line {n}: item is {type(item).__name__}, not an object")
            if (item.get("type") == "agent_message" and item.get("phase") == "final_answer"
                    and isinstance(item.get("text"), str)):
                turn_final = item["text"]
    if res.failure:
        return None
    if errored or ((started or turn_final is not None) and not completed):
        res.fail("aborted", f"turn did not complete: {res.extra.get('errors')}")
        return None
    if final is None:
        res.fail("missing_result", "no final_answer agent_message in a completed turn")
        return None
    return final


def _model(role_cfg, res) -> list[str] | None:
    try:
        model, flags = resolve_model(role_cfg, NAME, EFFORT_FLAGS)
    except Refusal as r:
        res.fail(r.kind, r.detail)
        return None
    res.requested_model = model
    return ["-m", model, *flags]


def review(packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
           out_dir: Path, job_id: str, attempt_id: str | None = None,
           sandbox: sb.Spec | None = None) -> InvocationResult:
    res = new_result(NAME, role_cfg, job_id, attempt_id, packet_dir)
    model = _model(role_cfg, res)
    if model is None:
        return res
    if not _auth_json().is_file():
        return res.fail("unconfigured", "codex auth.json not found")
    if sandbox is not None and (why := sb.problem()):
        return res.fail("isolation_unavailable", why)
    iso = REVIEW_ISO if sandbox is None else REVIEW_ISO_OUTER
    try:
        with _isolated_home(sandbox.deny if sandbox is not None else ()) as env:
            schema_arg, wrap = str(Path(schema).resolve()), None
            if sandbox is not None:  # the package (maybe inside the denied project) is not readable: a copy
                schema_arg = str(Path(env["CODEX_HOME"]) / "output-schema.json")
                Path(schema_arg).write_bytes(Path(schema).read_bytes())
                wrap = sb.wrapper(sandbox, Path(out_dir) / res.attempt_id, write_only=[env["CODEX_HOME"]])
                res.extra["sandbox"] = "outer_seatbelt"
            args = ["exec", "--json", *model, *iso, "--output-schema", schema_arg, safe_positional(prompt)]
            text = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(packet_dir), env,
                                       budget.timeout_s, out_dir, wrap))
    except sb.Unavailable as e:
        return res.fail("isolation_unavailable", str(e))
    if text is None:
        return res
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as e:
        return res.fail("malformed_json", f"final message is not JSON: {e}")
    return check_payload(res, payload, schema)


def implement(worktree: Path, packet_dir: Path, role_cfg: dict, session: str | None = None, *,
              prompt: str, out_dir: Path, job_id: str, budget: Budget,
              attempt_id: str | None = None) -> InvocationResult:
    """A fresh `exec -s workspace-write` in `worktree`. `session` is ignored on purpose: resuming
    would run read-only (ADR-0006), so the prompt must carry the previous round's findings."""
    res = new_result(NAME, role_cfg, job_id, attempt_id, worktree)
    model = _model(role_cfg, res)
    if model is None:
        return res
    if not _auth_json().is_file():
        return res.fail("unconfigured", "codex auth.json not found")
    res.extra.update(packet_dir=str(packet_dir), resume="not used (ADR-0006)", previous_session=session)
    args = ["exec", "--json", *model, *LEAD_ISO, safe_positional(prompt)]
    with _isolated_home() as env:
        text = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(worktree), env,
                                   budget.timeout_s, out_dir))
    if text is not None:
        res.payload = {"result": text}
    return res
