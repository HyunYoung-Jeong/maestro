"""Claude Code adapter (`claude -p`), options as verified in ADR-0002 / scripts/step0."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from .base import Budget, InvocationResult, Refusal, check_payload, new_result, resolve_model, run_cli

NAME = "claude"
EFFORT_FLAGS = {"--effort": ""}
BASE = ["-p", "--output-format", "json"]
# Reviewer isolation (ADR-0002 matrix rows "Global user instructions blocked", "Read-only reviewer").
REVIEW_ISO = ["--safe-mode", "--strict-mcp-config", "--tools", "Read,Grep,Glob",
              "--disallowedTools", "Edit,Write,Bash,WebFetch,WebSearch", "--permission-mode", "dontAsk",
              "--no-session-persistence"]
REVIEW_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# Lead (ADR-0006): lean context, acceptEdits, no Bash (denied in -p mode; the runtime runs checks).
LEAD = ["--safe-mode", "--strict-mcp-config", "--permission-mode", "acceptEdits",
        "--tools", "Read,Edit,Write,Glob,Grep"]
LEAD_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


def _prepare(role_cfg, budget: Budget, res: InvocationResult) -> list[str] | None:
    try:
        model, flags = resolve_model(role_cfg, NAME, EFFORT_FLAGS)
        if budget.max_usd is None:
            raise Refusal("unconfigured", "claude calls require budget.max_usd")
    except Refusal as r:
        res.fail(r.kind, r.detail)
        return None
    res.requested_model = model
    return [*BASE, "--model", model, *flags, "--max-budget-usd", f"{budget.max_usd:.2f}"]


def _parse(res: InvocationResult, stdout: str | None):
    """Harvest session/model/usage from the result object; return it (or None if unusable)."""
    if stdout is None:
        return None
    try:
        doc = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError as e:
        doc = e
    if not isinstance(doc, dict):
        if not res.failure:
            res.fail(*(("missing_result", "empty stdout") if doc is None
                       else ("malformed_json", f"stdout is not a JSON object: {doc}")))
        return None
    res.session_id = doc.get("session_id") or res.session_id
    models = sorted({m.get("canonicalModel") or k for k, m in (doc.get("modelUsage") or {}).items()
                     if isinstance(m, dict)})
    if models:
        res.observed_model = ",".join(models)
    if "usage" in doc or "total_cost_usd" in doc:
        res.usage = {"tokens": doc.get("usage"), "cost_usd": doc.get("total_cost_usd"),
                     "cost_basis": "list_price_estimate"}
        res.usage_reason = None
    res.extra["subtype"] = doc.get("subtype")
    if res.failure:
        return None
    if doc.get("is_error"):  # rule 2: never success, never "no changes"
        res.fail("aborted", f"is_error: {doc.get('subtype')} {doc.get('errors')}")
        return None
    return doc


def review(packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
           out_dir: Path, job_id: str, attempt_id: str | None = None) -> InvocationResult:
    res = new_result(NAME, role_cfg, job_id, attempt_id, packet_dir)
    head = _prepare(role_cfg, budget, res)
    if head is None:
        return res
    args = [*head, *REVIEW_ISO, "--json-schema", Path(schema).read_text("utf-8"), "--", prompt]
    doc = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(packet_dir), REVIEW_ENV,
                              budget.timeout_s, out_dir))
    if doc is None:
        return res
    if "structured_output" not in doc:
        return res.fail("missing_result", "no structured_output in result")
    return check_payload(res, doc["structured_output"], schema)


def implement(worktree: Path, packet_dir: Path, role_cfg: dict, session: str | None = None, *,
              prompt: str, out_dir: Path, job_id: str, budget: Budget,
              attempt_id: str | None = None) -> InvocationResult:
    """Start (pre-assigned --session-id) or resume (--resume) a lead session in `worktree`.
    Even a failed result keeps session_id; the caller must check the real diff (rule 2)."""
    res = new_result(NAME, role_cfg, job_id, attempt_id, worktree)
    head = _prepare(role_cfg, budget, res)
    if head is None:
        return res
    res.session_id = session or str(uuid.uuid4())
    res.extra["packet_dir"] = str(packet_dir)
    args = [*head, *LEAD, *(["--resume", session] if session else ["--session-id", res.session_id]),
            "--", prompt]
    doc = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(worktree), LEAD_ENV,
                              budget.timeout_s, out_dir))
    if doc is None:
        return res
    if not isinstance(doc.get("result"), str):
        return res.fail("missing_result", "no result text")
    res.payload = {"result": doc["result"]}
    return res
