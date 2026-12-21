# AGENTS.md — instructions for coding agents working on Maestro

Read this first in every new session. Read `docs/CURRENT_STATE.md` and the newest file in `docs/handoffs/` when the work depends on them: continuing earlier or unfinished work, a feature or fix that spans modules, architecture, a release, real-CLI calls, or choosing what to do next. For a question, a typo, a doc edit or a small self-contained fix, read only what the task touches.

## What this repo is
The Maestro runtime (`src/maestro/`) and its memory packages (`packages/`), plus Maestro's own dev docs. The copyable project template lives in a separate repo, `maestro-template` (ADR-0001).

## Source of truth
- Private specs, local only and git-ignored: `docs/MULTI_LLM_ORCHESTRATION_TEMPLATE_SPEC.md` (v1.7) and `docs/ADAPTIVE_SEMANTIC_MEMORY_SYSTEM_SPEC.md` (v1.0). If they are present, they are authoritative. Never commit them, quote them at length in tracked files, or make code/tests depend on them.
- Approved plan: `docs/IMPLEMENTATION_PLAN.md`. Decisions: `docs/decisions/`. If the specs conflict or are unclear, do not guess. Record the issue and ask the human.

## Rules
1. Never invent CLI flags, APIs or model IDs. Use only what `docs/decisions/` records as verified for the installed version. Everything else is `unverified`.
2. No hard-coded model/provider settings in code. They belong in config (`models.yaml`, role policy).
3. Label every capability and test result **real / fake / unverified** in `docs/TEST_RESULTS.md`. Never report unfinished work as done.
4. No external data transfer, paid model calls, or permission escalation beyond what the human approved (see ADR-0001 D4 for the current budget).
5. Never send secrets, private specs, or personal data to model providers. Real-CLI tests use harmless canary fixtures only.
6. Do not run `git push`, create remotes, or change GitHub settings without explicit human approval.
7. Record each architectural decision as `docs/decisions/ADR-NNNN-<slug>.md` in its own commit.
8. Before you end a work session, update what your work made untrue, and nothing else:
   - `docs/CURRENT_STATE.md` when a capability, a release, a known limit or a verification status changed.
   - A handoff in `docs/handoffs/`, ending with **one next action**, when work stays unfinished, or a decision, risk or open approval must reach the next session.
   - Neither for read-only work or a small finished change that its commit already explains. In doubt about risky or unfinished work, write the handoff.
9. Keep the scope small: stdlib first, and add no new dependency without a reason recorded in an ADR.

## Layout
`src/maestro/` runtime · `packages/memory-interface/` provider API v1 · `packages/semantic-memory/` File/Tree providers · `scripts/step0/` CLI capability probes · `scripts/p9/` template/release checks · `scripts/p10/` memory benchmark · `tests/`
