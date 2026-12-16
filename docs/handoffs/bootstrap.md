# Handoff — bootstrap (P1 → P2)

- Task: Maestro setup, Step 0/1 verification
- Done: P0 (ADR-0001) and P1 (ADR-0002: real support matrix, adapter rules, manual cross-review baseline).
- Verified: `docs/TEST_RESULTS.md`. Raw evidence in git-ignored `.maestro/step0/`.
- Open: subagent observation and interactive controllers not measured. GitHub remote not created (needs approval). No Slack workspace yet.
- Related decisions: ADR-0001, ADR-0002.

**Next action:** start P2. Create `packages/memory-interface` (types, Protocol, errors, contract fixture, FakeProvider) and the `maestro` runtime skeleton (SQLite WAL state, §4.4 transition table as data, `flow new/attach-request/attach-answer/submit/status`, brief v2 / plan v3 schemas, fake adapter). Delegate the two in parallel with clear file ownership.
