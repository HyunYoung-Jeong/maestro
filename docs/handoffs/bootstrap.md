# Handoff — bootstrap (P9 done → P10 optional / release prep)

- Task: Maestro MVP after the approved P5–P9 re-plan (IMPLEMENTATION_PLAN §7).
- Done: P0–P9. P9: `maestro-template` (public, GitHub) with `dev/bootstrap` (pin, `--dev`, `--release`), `dev/flow`, `[runtime]` pin to maestro f446044; install origin in doctor/status/events; `flow drive` (headless A/B/C, one drive per run); real mode C; `metrics.json`; two template-derived projects ran real tasks (ADR-0010). MVP checklist: `docs/MVP_ACCEPTANCE.md`.
- Verified: `docs/TEST_RESULTS.md` — 768 tests on Python 3.12 and 3.14; real A/B/C; real GitHub install/upgrade/rollback; real Gemini roles (P8).
- Not verified: real Slack transport (needs a user-created app), iTerm2 `-CC` GUI, a scheduler for `reporting.tick`, Gemini roles above effort low, model comparisons with repeated samples, Korean manuscript quality. Codex/agy report no cost.
- Open: real calls used 127 under the relaxed budget (ADR-0001 amendment). The template pin must be bumped (`scripts/p9/set_pin.py`) after each runtime release. `maestro` v0.1.0 tagged (295c987); `maestro-template` v0.1.0 pins it. Evaluation projects live locally in `~/Developer/personal/maestro-eval/` (not on GitHub).
- Lessons: `grep` is a wrapper (use `/usr/bin/grep`); run long jobs under `caffeinate -i` as tracked background tasks; never type a SHA from memory, use `git rev-parse`; Maestro working dirs must not be under `~/.claude/` when Claude leads.

**Next action:** Get the human's answers on a license and a GitHub Release page, then the real Slack test (needs a user-created Slack app) or the optional P10.
