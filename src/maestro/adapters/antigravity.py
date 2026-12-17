"""Antigravity (`agy`) adapter: structured, read-only calls only (ADR-0002 rule 6).

Effort is encoded in the model ID (effort_map[effort].model_id); `--effort` is never passed.
No `implement`: leads are Claude/Codex, and agy write mode is unverified. `review` is the one
structured call (any schema): reviewers and the Neon/Carbon/Hydrogen specialist jobs use it.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from .. import sandbox as sb
from .base import EFFORT_FLAGS, Budget, InvocationResult, Refusal, check_payload, new_result, resolve_model, run_cli

NAME = "agy"
ADAPTER = "antigravity"
KILL_GRACE_S = 5  # agy gets --print-timeout first; we kill the group only if it overruns
READ_ONLY = ["--mode", "plan", "--sandbox", "--settings", json.dumps(
    {"permissions": {"deny": ["command(*)", "write_file(*)", "mcp(*)", "read_url(*)",
                              "execute_url(*)", "download_url(*)"]}})]
# agy 1.5.32 when its sign-in has lapsed (observed 2026-12-17): it prints this and waits 60 s for a login.
ABORT_ON = {"Authentication required": "auth_required"}
AUTH_HINT = "agy is not signed in: run `agy login` (or `agy` once interactively), then retry"


def _agy_error(stderr_path) -> dict | None:
    """The last `AGY_ERROR: {json}` line agy 1.5.32 prints on stderr, if any."""
    try:
        lines = Path(stderr_path).read_text("utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        return None
    for line in reversed(lines):
        if line.startswith("AGY_ERROR: "):
            try:
                doc = json.loads(line[len("AGY_ERROR: "):])
            except json.JSONDecodeError:
                return None
            return doc if isinstance(doc, dict) else None
    return None


def review(packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
           out_dir: Path, job_id: str, attempt_id: str | None = None, sandbox=None) -> InvocationResult:
    res = new_result(ADAPTER, role_cfg, job_id, attempt_id, packet_dir)
    try:
        model, _ = resolve_model(role_cfg, ADAPTER, EFFORT_FLAGS[ADAPTER])  # {}: no flags, so no --effort
        if not role_cfg["effort_map"][role_cfg["effort"]].get("model_id"):
            raise Refusal("unconfigured", "agy effort must map to a model ID suffix (effort_map.model_id)")
    except Refusal as r:
        return res.fail(r.kind, r.detail)
    res.requested_model = model
    wrap = None
    if sandbox is not None:  # like Claude: reads outside the packet denied, writes default (agy 1.5.32 probes)
        try:
            wrap = sb.wrapper(sandbox, Path(out_dir) / res.attempt_id)
        except sb.Unavailable as e:
            return res.fail("isolation_unavailable", str(e))
        res.extra["sandbox"] = "outer_seatbelt"
    args = ["--output-format", "json", "--print-timeout", f"{math.ceil(budget.timeout_s)}s",
            "--model", model, *READ_ONLY, "--json-schema", Path(schema).read_text("utf-8"),
            "-p=" + prompt]
    stdout = run_cli(res, NAME, args, prompt, len(args) - 1, Path(packet_dir), {},
                     budget.timeout_s + KILL_GRACE_S, out_dir, wrap, abort_on=ABORT_ON)
    if res.failure == "auth_required" or (res.failure == "nonzero_exit" and "authentication failed" in res.failure_detail):
        return res.fail("auth_required", AUTH_HINT)
    if stdout is None:
        return res
    if res.failure == "nonzero_exit" and (err := _agy_error(res.stderr_path)) \
            and err.get("reason") == "print_timeout":  # agy's own --print-timeout fired
        res.fail("timeout", f"agy print_timeout: {err.get('short_error')}")
    try:
        doc = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError as e:
        doc = e
    if not isinstance(doc, dict):
        if not res.failure:
            res.fail(*(("missing_result", "empty stdout") if doc is None
                       else ("malformed_json", f"stdout is not a JSON object: {doc}")))
        return res
    res.session_id = doc.get("conversation_id") or None
    if isinstance(doc.get("usage"), dict):
        res.usage, res.usage_reason = {"tokens": doc["usage"]}, None
    if res.failure:
        return res
    if doc.get("status") != "SUCCESS":
        if (err := _agy_error(res.stderr_path)) and err.get("reason") == "print_timeout":  # whatever the exit code
            return res.fail("timeout", f"agy print_timeout: {err.get('short_error')}")
        return res.fail("aborted", f"status {doc.get('status')!r}: {doc.get('error')}")
    if "structured_output" not in doc:
        return res.fail("missing_result", "no structured_output in result")
    return check_payload(res, doc["structured_output"], schema)
