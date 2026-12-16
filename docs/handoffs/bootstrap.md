# Handoff — bootstrap (P3 → P4)

- Task: Maestro first delivery (P0–P4)
- Done: P0, P1 (ADR-0002), P2 (ADR-0003), P3 FileMemoryProvider (ADR-0004 and its amendments).
- Verified: see `docs/TEST_RESULTS.md`. 139 tests on 3.12 and 3.14. The P3 Codex review completed, and 11 of its 12 findings were fixed with regression tests.
- Open: ADR-0003/0004 items await human confirmation. No remote, by human instruction. Real-call budget used so far: about 30 calls.
- Lesson: in this shell `grep` is a wrapper function. Use `/usr/bin/grep` in wait loops, or wait on the process itself.

**Next action:** P4. Build context packets (L0–L3, manifest hash), context routing, the memory bridge to FileMemoryProvider, the worktree workspace with diff-scope checks, the review job and respond, decision commits, the real adapters (ADR-0002 options only), and `flow demo --fake --execution claude_lead|codex_lead`.
