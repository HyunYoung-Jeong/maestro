"""Deterministic fake adapter with the same contract as the real ones.

Scenario: {(role, n): step, role: step} where n is the 1-based call number for that role
(reviews and implements counted separately); the role-only key is the default. A step is
    {"findings": [...]}            review result (validated against the schema)
    {"failure": "<kind>"}           any of base.FAILURES
    {"delay": seconds}              sleeps; >= budget.timeout_s yields "timeout"
    {"write": {"rel/path": "text"}} implement: files written into the worktree
    {"classification": {...}}       classify (question routing, P6): returned as the payload
Missing step -> review returns {"findings": []}, implement writes nothing, classify routes to "human".
"""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

from .base import Budget, InvocationResult, check_payload, new_result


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
        step = self.scenario.get((role, self._n[(method, role)]), self.scenario.get(role, {}))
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
        if res.failure:
            return res
        return check_payload(res, {"findings": step.get("findings", [])}, schema)

    def implement(self, worktree: Path, packet_dir: Path, role_cfg: dict, session: str | None = None, *,
                  prompt: str, out_dir: Path, job_id: str, budget: Budget | None = None,
                  attempt_id: str | None = None) -> InvocationResult:
        res, step = self._step("implement", role_cfg, job_id, budget, attempt_id, worktree)
        res.session_id = session or f"fake-session-{job_id}"
        if res.failure:
            return res
        for rel, text in (step.get("write") or {}).items():
            path = Path(worktree) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, "utf-8")
        res.payload = {"result": step.get("result", "fake implementation done")}
        return res

    def classify(self, cwd: Path, role_cfg: dict, *, prompt: str, job_id: str,
                 attempt_id: str | None = None) -> InvocationResult:
        """Question classification (Neon, spec 4.7). Real Neon calls are P8; only fake exists."""
        res, step = self._step("classify", role_cfg, job_id, None, attempt_id, cwd)
        res.extra["prompt"] = prompt
        if not res.failure:
            res.payload = step.get("classification") or {"route": "human"}
        return res
