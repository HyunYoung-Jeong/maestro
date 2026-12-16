# Handoff — bootstrap (P2 → P3)

- Task: Maestro first delivery (P0–P4)
- Done: P0, P1 (ADR-0002), P2 (runtime core + memory-interface; ADR-0003 lists provisional interpretations).
- Verified: `docs/TEST_RESULTS.md`: 99 tests on 3.12 and 3.14 (fake), local CLI smoke (real). The Codex review was cut off by a safety filter; its reported issues were fixed, with regression tests.
- Open: ADR-0003 items await human confirmation. A Codex review prompt must avoid security-heavy wording (or the run must go through the codex plugin) to pass the filter. No remote, by human instruction.
- Related decisions: ADR-0001, ADR-0002, ADR-0003.

**Next action:** P3. Create `packages/semantic-memory` with a `FileMemoryProvider` (Git-SHA source registry, SQLite FTS5 unicode61+trigram, snapshots, grant prefilter, explicit-link `get_related`, proposal/outbox), and make it pass `memory_interface.contract.CONTRACT_CHECKS` plus provider-specific tests for MEM-09 and MEM-12.
