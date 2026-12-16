# Handoff — bootstrap (P7 done → P8)

- Task: Maestro MVP after the approved P5–P9 re-plan (IMPLEMENTATION_PLAN §7).
- Done: P0–P4 (fake), P5 (real): `effort_map`, real-call cap, runtime commit with scope check, `flow doctor`, `flow demo --real`. Modes A and B completed on real CLIs (ADR-0006). P6 (fake): question box, fake Slack bridge, reports, `watch`, `cancel`, `start` (ADR-0007). P7 (fake, isolation real): mode C, risk-based multi-phase blind review, OS-level reviewer isolation (ADR-0008).
- Verified: `docs/TEST_RESULTS.md` — 532 tests on Python 3.12 and 3.14; real A/B runs `done`; Codex reviews after P3, P4 and P5, all accepted findings fixed with regression tests.
- Not verified: real Slack transport (stub), iTerm2 `-CC` GUI, a scheduler that calls `reporting.tick`, Gemini roles (agy is now 1.5.32, measured on 1.5.31), mode C, Slack, iTerm2. Codex never reports cost or the model actually used.
- Open: real calls used 45; the human relaxed the budget (ADR-0001 amendment); ADR-0008 trade-off on worker attribution ties; provisional items in ADR-0003/0004/0005 await confirmation. The P5 real-call budget (~20) is used up; P8/P9 need their own approval. Maestro working dirs must not be under `~/.claude/` when Claude leads.
- Lessons: `grep` in this shell is a wrapper (use `/usr/bin/grep`); run long jobs as tracked background tasks; zsh aborts a `&&` chain on an unmatched glob.

**Next action:** With the human's go-ahead, start P8 (Gemini roles Neon/Carbon/Hydrogen via agy, ~10 real calls; probe agy 1.5.32 first, including reviewer isolation) per IMPLEMENTATION_PLAN §7.2.
