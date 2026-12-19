"""Claude Code adapter (`claude -p`), options as verified in ADR-0002 / scripts/step0."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from . import base
from .. import sandbox as sb
from .base import Budget, InvocationResult, Refusal, check_payload, new_result, resolve_model, run_cli

NAME = "claude"
EFFORT_FLAGS = base.EFFORT_FLAGS[NAME]
# stream-json (requires --verbose with -p; ADR-0013): one event per line as the session works, so a
# terminal pane can follow the attempt's stdout live; the last line is the same result object as json
BASE = ["-p", "--output-format", "stream-json", "--verbose"]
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
    """Harvest session/model/usage from the result object; return it (or None if unusable).
    Success is only `type: result, subtype: success, is_error: false` (Step 0 / P5 outputs)."""
    if stdout is None:
        return None
    try:
        return _envelope(res, stdout)
    except Exception as e:  # noqa: BLE001 - odd nesting (modelUsage: [1], ...) is malformed output
        if not res.failure:
            res.fail("malformed_json", f"unparseable result envelope: {type(e).__name__}: {e}")
        return None


def _result_event(stdout: str):
    """The result object: the whole stdout (json mode), else the LAST non-empty line (stream-json).
    Only that line counts: an earlier result followed by anything else is not a success. Events are
    split on "\n" only (U+2028 inside a JSON string is not a line break)."""
    if not stdout.strip():
        return None
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        pass
    last = [line for line in stdout.split("\n") if line.strip()][-1]
    try:
        return json.loads(last)
    except json.JSONDecodeError as e:
        return e


def _envelope(res: InvocationResult, stdout: str):
    doc = _result_event(stdout)
    if not isinstance(doc, dict):
        if not res.failure:
            res.fail(*(("missing_result", "empty stdout") if doc is None
                       else ("malformed_json", f"stdout is not a JSON object: {doc}")))
        return None
    res.session_id = doc.get("session_id") or res.session_id
    usage_by_model = doc.get("modelUsage") or {}
    if not isinstance(usage_by_model, dict):
        raise TypeError(f"modelUsage is {type(usage_by_model).__name__}, not an object")
    models = sorted({m.get("canonicalModel") or k for k, m in usage_by_model.items() if isinstance(m, dict)})
    if models:
        res.observed_model = ",".join(models)
    if "usage" in doc or "total_cost_usd" in doc:
        res.usage = {"tokens": doc.get("usage"), "cost_usd": doc.get("total_cost_usd"),
                     "cost_basis": "list_price_estimate"}
        res.usage_reason = None
    res.extra["subtype"] = doc.get("subtype")
    if res.failure:
        return None
    # rule 2: never success, never "no changes" (e.g. exit 0 with subtype error_max_budget_usd)
    if doc.get("type") != "result" or doc.get("subtype") != "success" or doc.get("is_error") is not False:
        res.fail("aborted", f"not a successful result: type={doc.get('type')!r} subtype={doc.get('subtype')!r} "
                 f"is_error={doc.get('is_error')!r} {doc.get('errors') or ''}")
        return None
    return doc


def review(packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
           out_dir: Path, job_id: str, attempt_id: str | None = None,
           sandbox: sb.Spec | None = None) -> InvocationResult:
    res = new_result(NAME, role_cfg, job_id, attempt_id, packet_dir)
    head = _prepare(role_cfg, budget, res)
    if head is None:
        return res
    wrap = None
    if sandbox is not None:  # reads outside the packet denied by the OS (writes stay default: ~/.claude)
        try:
            wrap = sb.wrapper(sb.for_adapter(sandbox, NAME)[0], Path(out_dir) / res.attempt_id)
        except sb.Unavailable as e:
            return res.fail("isolation_unavailable", str(e))
        res.extra["sandbox"] = "outer_seatbelt"
    args = [*head, *REVIEW_ISO, "--json-schema", Path(schema).read_text("utf-8"), "--", prompt]
    doc = _parse(res, run_cli(res, NAME, args, prompt, len(args) - 1, Path(packet_dir), REVIEW_ENV,
                              budget.timeout_s, out_dir, wrap))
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
