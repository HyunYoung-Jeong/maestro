"""Codex adapter (`codex exec --json`), options as verified in ADR-0002 / scripts/step0.

Not used: `--` before the prompt and `-s` on `exec resume` (unverified); `-o` (verified in
ADR-0006, but not needed: the final answer is read from the `--json` event stream).
Leads never `exec resume` (ADR-0006: a resumed thread runs read-only); every lead round is a
fresh `exec -s workspace-write` whose prompt carries the packet and the previous findings.
"""

from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .base import (Budget, InvocationResult, Refusal, check_payload, new_result, resolve_model,
                   run_cli, safe_positional)

NAME = "codex"
EFFORT_FLAGS = {"-c": "model_reasoning_effort="}
# Rule 4 + baseline.py reviewer argv.
REVIEW_ISO = ["-s", "read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules",
              "--skip-git-repo-check"]


LEAD_ISO = ["-s", "workspace-write", "--ignore-user-config", "--ignore-rules"]


def _auth_json() -> Path:
    return Path.home() / ".codex" / "auth.json"


@contextmanager
def _isolated_home():
    """Fresh CODEX_HOME holding only a symlink to auth.json: ~/.codex/AGENTS.md is not loaded."""
    with tempfile.TemporaryDirectory(prefix="maestro-codexhome-") as home:
        (Path(home) / "auth.json").symlink_to(_auth_json())
        yield {"CODEX_HOME": home}


def _parse(res: InvocationResult, stdout: str | None) -> str | None:
    """Read the event stream: thread id, usage, and the final agent_message text."""
    if stdout is None:
        return None
    final = None
    completed = errored = False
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
            continue
        kind = ev.get("type")
        if kind == "thread.started":
            res.session_id = ev.get("thread_id") or res.session_id
        elif kind == "turn.completed":
            completed = True
            if isinstance(ev.get("usage"), dict):
                res.usage, res.usage_reason = {"tokens": ev["usage"]}, None
        elif kind in ("turn.failed", "error"):
            errored = True
            res.extra.setdefault("errors", []).append(ev)
        elif kind == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                final = item["text"]
    if res.failure:
        return None
    if errored or (final is not None and not completed):
        res.fail("aborted", f"turn did not complete: {res.extra.get('errors')}")
        return None
    if final is None:
        res.fail("missing_result", "no agent_message in event stream")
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
           out_dir: Path, job_id: str, attempt_id: str | None = None) -> InvocationResult:
    res = new_result(NAME, role_cfg, job_id, attempt_id, packet_dir)
    model = _model(role_cfg, res)
    if model is None:
        return res
    if not _auth_json().is_file():
        return res.fail("unconfigured", "codex auth.json not found")
    args = ["exec", "--json", *model, *REVIEW_ISO, "--output-schema", str(Path(schema).resolve()),
            safe_positional(prompt)]
    with _isolated_home() as env:
        text = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(packet_dir), env,
                                   budget.timeout_s, out_dir))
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
