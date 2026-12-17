# Handoff — bootstrap (P8 done → P9)

- Task: Maestro MVP after the approved P5–P9 re-plan (IMPLEMENTATION_PLAN §7).
- Done: P0–P4 (fake), P5 (real): adapters, `flow doctor`, `flow demo --real` A/B (ADR-0006). P6 (fake): question box, fake Slack, reports, `watch`, `cancel`, `start` (ADR-0007). P7 (fake, isolation real): mode C, risk-based blind review, reviewer `sandbox-exec` isolation (ADR-0008). P8 (real): Neon/Carbon/Hydrogen via agy, placeholder drafts, quote-checked document routes, the two-reviewer document gate, bound fallbacks (ADR-0009).
- Verified: `docs/TEST_RESULTS.md` — 673 tests on Python 3.12 and 3.14; every `scripts/step0/probe_p8.py` step passed on real CLIs; three Codex reviews of P8, all findings fixed or accepted.
- Not verified: real Slack transport, iTerm2 `-CC` GUI, a scheduler that calls `reporting.tick`, a real mode C run, Gemini roles above effort low. Codex and agy never report cost; agy never reports the model it used.
- Open: real calls used 113 under the relaxed budget (ADR-0001 amendment). agy is flaky (sign-in lapse, model list failing to load, a 5 min timeout); retries recovered each time. State DBs now carry a schema version and older `.maestro` state must be recreated. The two test-suite "hangs" were the Mac sleeping (16 watchdog runs; `pmset` log matches) — run long jobs under `caffeinate -i`. agy now fails fast as `auth_required` on a lapsed sign-in; `maestro doctor --auth` checks sign-in and quota.
- Lessons: `grep` in this shell is a wrapper (use `/usr/bin/grep`); run long jobs as tracked background tasks; zsh aborts a `&&` chain on an unmatched glob; Maestro working dirs must not be under `~/.claude/` when Claude leads.

**Next action:** The public `maestro-template` repo exists (empty, approved 2026-12-17). Start P9 (template extraction and evaluation, including a real mode C run) per IMPLEMENTATION_PLAN §7.2.
