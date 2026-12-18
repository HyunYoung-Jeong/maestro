# Handoff — bootstrap (P9 done → P10 optional / release prep)

- Task: Maestro MVP after the approved P5–P9 re-plan (IMPLEMENTATION_PLAN §7).
- Done: P0–P9. P9: `maestro-template` (public, GitHub) with `dev/bootstrap` (pin, `--dev`, `--release`), `dev/flow`, `[runtime]` pin to maestro f446044; install origin in doctor/status/events; `flow drive` (headless A/B/C, one drive per run); real mode C; `metrics.json`; two template-derived projects ran real tasks (ADR-0010). MVP checklist: `docs/MVP_ACCEPTANCE.md`.
- Verified: `docs/TEST_RESULTS.md` — 768 tests on Python 3.12 and 3.14; real A/B/C; real GitHub install/upgrade/rollback; real Gemini roles (P8).
- Not verified: Slack disconnect/redelivery (the round trip is real), iTerm2 `-CC` GUI, a scheduler for `reporting.tick`, Gemini roles above effort low, model comparisons with repeated samples, Korean manuscript quality. Codex/agy report no cost.
- Open: real calls used 127 under the relaxed budget (ADR-0001 amendment). The template pin must be bumped (`scripts/p9/set_pin.py`) after each runtime release. Released: `maestro` v0.1.0 (295c987) and v0.1.1 (03cbf2a, MIT license); `maestro-template` v0.1.1 pins v0.1.1. GitHub Release pages exist for all three tags (marked pre-release). Evaluation projects live locally in `~/Developer/personal/maestro-eval/` (not on GitHub).
- Lessons: `grep` is a wrapper (use `/usr/bin/grep`); run long jobs under `caffeinate -i` as tracked background tasks; never type a SHA from memory, use `git rev-parse`; Maestro working dirs must not be under `~/.claude/` when Claude leads.

- Live panes (branch `feat/live-panes`, ADR-0013): `maestro tail` follows each provider's calls; `start --run` shows them side by side; Claude uses stream-json. Real-call total 139.

- Released v0.3.0 (898d460): live panes + opt-in tree memory; `maestro-template` v0.3.0 (c3797f4) pins it. GitHub pre-release pages exist for both.

- The human's new-project test (stages 1–3) passed; its gaps are documented in the template. Released v0.3.1 (e867cfd): `start --run` gives each run its own tmux window; `maestro-template` v0.3.1 (001059a) pins it.

**Next action:** Ask the human what to work on next: for example a stage with a brief that makes the reviewer find something (exercising the fix loop), `parallel` mode with both panes busy, or Slack questions during a real run.
