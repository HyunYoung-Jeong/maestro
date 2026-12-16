# Current State

_Derived summary. Last updated 2026-12-16._

| Phase | Status |
|---|---|
| P0 repo init + docs | **done** (ADR-0001) |
| P1 CLI probes + Step 1 manual baseline | **done**: support matrix and adapter rules in ADR-0002 (real) |
| P2 core runtime + memory-interface | **done**: 99 tests (fake), CLI new/attach/submit/status, review fixes, ADR-0003 provisional interpretations |
| P3 FileMemoryProvider | **next** |
| P4 | not started |
| P5–P9 | to be re-planned using ADR-0002 (re-approval required) |

**Code:** `src/maestro/` (runtime core), `packages/memory-interface/` (API v1 + fake + contract suite), `scripts/step0/`. Dev env: `.venv` (Python 3.12) with `pip install -e . -e packages/memory-interface`. **Remote:** none (needs approval).

**Still unverified:** subagent/worker event observation, interactive controllers, background completion notification, Agent Teams panes, Neon/Carbon at high effort, network denial as a sandbox property, Slack.
