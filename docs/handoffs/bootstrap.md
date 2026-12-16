# Handoff — bootstrap (P0 → P1)

- Task: Maestro repository setup and Step 0 preparation
- Done: P0. Repo initialized, specs git-ignored, dev docs and ADR-0001 committed.
- Verified: see `docs/TEST_RESULTS.md` (P0 rows).
- Open / blocked: GitHub remotes not created (needs human approval). Slack workspace not available yet.
- Related decisions: ADR-0001.

**Next action:** write `scripts/step0/` probes against a throwaway fixture repo under a temp dir, and run them within the D4 budget, covering headless structured output, resume, read-only, and canary isolation for claude, codex and agy. Then record the support matrix as ADR-0002.
