# Current State

_Derived summary. Last updated 2026-12-16._

| Phase | Status |
|---|---|
| P0 repo init + docs | **done** (ADR-0001) |
| P1 CLI probes + Step 1 manual baseline | **done**: support matrix and adapter rules in ADR-0002 (real) |
| P2 core runtime + memory-interface | **done**: 99 tests (fake), CLI new/attach/submit/status, review fixes, ADR-0003 provisional interpretations |
| P3 FileMemoryProvider | **done**: 139 tests (3.12/3.14), Codex review fixes, ADR-0004 |
| P4 orchestration + context routing + A/B | **next** |
| P5–P9 | to be re-planned using ADR-0002 (re-approval required) |

**Code:** `src/maestro/` (runtime core), `packages/memory-interface/` (API v1 + fake + contract suite), `packages/semantic-memory/` (FileMemoryProvider), `scripts/step0/`. Dev env: `.venv` (Python 3.12) with `pip install -e . -e packages/memory-interface -e packages/semantic-memory`. **Remote:** none (needs approval).

**Still unverified:** subagent/worker event observation, interactive controllers, background completion notification, Agent Teams panes, Neon/Carbon at high effort, network denial as a sandbox property, Slack.
