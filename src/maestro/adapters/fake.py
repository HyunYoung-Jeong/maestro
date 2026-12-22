"""Deterministic fake adapter with the same contract as the real ones.

Scenario: {(role, n): step, role: step} where n is the 1-based call number for that role
(reviews and implements counted separately); the role-only key is the default. A step is
    {"findings": [...]}            review result (validated against the schema; `kind` defaults to defect)
    {"verdicts": [...]}             reveal/reconciliation verdicts on earlier findings
    {"failure": "<kind>"}           any of base.FAILURES
    {"delay": seconds}              sleeps; >= budget.timeout_s yields "timeout"
    {"write": {"rel/path": "text"}} implement: files written into the worktree
    {"if_prompt": [{"contains": [..], "write": {..}}]}  implement: extra writes of the first rule
                                    whose every needle is in the prompt (a model following its input)
    {"classification": {...}}       classify (question routing): the payload
    {"output": {...}}               any specialist call (structured): the payload
Missing step -> review returns {"findings": []}, implement writes nothing, structured returns its default.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from pathlib import Path

from .base import FINDINGS_SCHEMA, Budget, InvocationResult, check_payload, new_result


def _inside(worktree: Path, rel: str) -> Path | None:
    """worktree/rel if `rel` is relative, has no `..`, and resolves (symlinks followed) inside the
    worktree without the final component being a symlink; else None."""
    parts = Path(rel).parts
    if not rel or Path(rel).is_absolute() or ".." in parts:
        return None
    root, path = worktree.resolve(), worktree / rel
    if path.is_symlink() or not path.parent.resolve().is_relative_to(root):
        return None
    return path


def _write_beneath(worktree: Path, rel: str, text: str) -> None:
    """Write worktree/rel walking one component at a time from a directory fd, each opened with
    O_NOFOLLOW (a component swapped for a symlink after _inside() fails instead of escaping), and
    never through a hard link (an existing file with more than one link is refused)."""
    *dirs, name = Path(rel).parts
    worktree.mkdir(parents=True, exist_ok=True)  # the root itself is the caller's
    fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for d in dirs:
            try:
                os.mkdir(d, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            nxt = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644, dir_fd=fd)
        with os.fdopen(out, "w", encoding="utf-8") as f:
            if (links := os.fstat(out).st_nlink) > 1:
                raise OSError(f"{rel} has {links} hard links")
            f.truncate(0)
            f.write(text)
    finally:
        os.close(fd)


class FakeAdapter:
    name = "fake"

    def __init__(self, scenario: dict | None = None):
        self.scenario = scenario or {}
        self.calls: list[tuple[str, str, str]] = []  # (method, role, job_id)
        self._n: Counter = Counter()

    def count(self, method: str | None = None, role: str | None = None) -> int:
        return sum(1 for m, r, _ in self.calls if (method in (None, m)) and (role in (None, r)))

    def _step(self, method: str, role_cfg: dict, job_id: str, budget: Budget | None,
              attempt_id, cwd) -> tuple[InvocationResult, dict]:
        role = role_cfg.get("role", "?")
        self.calls.append((method, role, job_id))
        self._n[(method, role)] += 1
        n, sc = self._n[(method, role)], self.scenario  # "method:role#n" / "method:role" win over "role#n" / "role"
        step = sc.get((f"{method}:{role}", n), sc.get(f"{method}:{role}", sc.get((role, n), sc.get(role, {}))))
        res = new_result(self.name, role_cfg, job_id, attempt_id, cwd,
                         requested_model=f"fake:{role_cfg.get('model_ref')}")
        res.observed_model = res.requested_model
        res.argv, res.exit_code, res.duration_s = ["fake", method], 0, 0.0
        delay = step.get("delay", 0)
        if budget is not None and delay >= budget.timeout_s:
            res.exit_code = None
            res.fail("timeout", f"fake delay {delay}s >= {budget.timeout_s}s")
        elif delay:
            time.sleep(delay)
        if step.get("failure") and not res.failure:
            res.fail(step["failure"], "fake scenario")
        return res, step

    def review(self, packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
               out_dir: Path, job_id: str, attempt_id: str | None = None) -> InvocationResult:
        res, step = self._step("review", role_cfg, job_id, budget, attempt_id, packet_dir)
        if out_dir is not None:  # what the model boundary received, as implement() records it
            d = Path(out_dir) / (attempt_id or job_id)
            d.mkdir(parents=True, exist_ok=True)
            (d / "prompt.txt").write_text(prompt, encoding="utf-8")
        if res.failure:
            return res
        payload = {"findings": step.get("findings", [])}
        if Path(schema).name != FINDINGS_SCHEMA.name and isinstance(payload["findings"], list):  # v2: `kind` (ADR-0027)
            payload["findings"] = [{"kind": "defect", **f} if isinstance(f, dict) else f for f in payload["findings"]]
        if "verdicts" in step or Path(schema).name.startswith("review-verdicts"):
            payload["verdicts"] = step.get("verdicts", [])  # reveal/reconciliation (spec 4.10)
        return check_payload(res, payload, schema)

    def implement(self, worktree: Path, packet_dir: Path, role_cfg: dict, session: str | None = None, *,
                  prompt: str, out_dir: Path, job_id: str, budget: Budget | None = None,
                  attempt_id: str | None = None) -> InvocationResult:
        res, step = self._step("implement", role_cfg, job_id, budget, attempt_id, worktree)
        res.session_id = session or f"fake-session-{job_id}"
        if out_dir is not None:  # what the model boundary received, for tests that check the lead's input
            d = Path(out_dir) / (attempt_id or job_id)
            d.mkdir(parents=True, exist_ok=True)
            (d / "prompt.txt").write_text(prompt, encoding="utf-8")
        if res.failure:
            return res
        writes = dict(step.get("write") or {})
        for rule in step.get("if_prompt") or ():  # a model that follows its input: first matching rule wins
            if all(needle in prompt for needle in rule["contains"]):
                writes.update(rule.get("write") or {})
                break
        for rel, text in writes.items():
            path = _inside(Path(worktree), rel)
            if path is None:  # nothing outside the worktree is ever touched
                return res.fail("adapter_error", f"fake write {rel!r} leaves the worktree")
            try:
                _write_beneath(Path(worktree), rel, text)
            except OSError as e:
                return res.fail("adapter_error", f"fake write {rel!r} refused: {e}")
        res.payload = {"result": step.get("result", "fake implementation done")}
        return res

    def structured(self, packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
                   out_dir: Path, job_id: str, attempt_id: str | None = None, method: str = "structured",
                   default: dict | None = None) -> InvocationResult:
        """Specialist calls (classification, drafts, advice, documents, document reviews), counted
        per `method`. Payload: step "output", else "classification", else {"findings": ...}, else
        `default`; validated against `schema` like a real result."""
        res, step = self._step(method, role_cfg, job_id, budget, attempt_id, packet_dir)
        res.extra["prompt"] = prompt  # fake only: what a model would have received, for tests
        res.extra["packet"] = {str(p.relative_to(packet_dir)): p.read_text("utf-8")
                               for p in sorted(Path(packet_dir).rglob("*")) if p.is_file()}
        if res.failure:
            return res
        payload = step["output"] if "output" in step else step["classification"] if "classification" in step \
            else {"findings": step["findings"]} if "findings" in step else default
        return check_payload(res, payload, schema)
