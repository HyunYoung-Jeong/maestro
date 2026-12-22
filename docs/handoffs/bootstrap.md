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

- Studio + interactive controller (branch `feat/interactive-panes`, ADR-0014): `start --studio`; `controller: interactive` tasks run in the real Claude Code / Codex apps (Stop hook / notify end of turn). Real demo done after a fix (Codex's title turn quotes the prompt: match the exact message). Codex review fixed. Folder trust is the human's to answer in each pane (Claude asks per git repository). Template conductor text waits on local branch `feat/studio-conductor` in maestro-template. Real-call total about 155.

- Released v0.4.0 (1c2058a, PR #3): the studio and the interactive controller; `maestro-template` v0.4.0 (61bf67f) pins it with the agy conductor section. GitHub pre-release pages for both.

- agy as conductor drove a whole real run in a fresh v0.4.0 template project (done in round 1; it stopped for approval before submit and before merge). Open: a modal in an app pane (Codex's rate-limit menu) would swallow a typed follow-up; detect it before `send-keys`.

- Released v0.4.1 (ed64c0f, PR #4): typed follow-ups wait out app menus; the studio starts Claude Code and Codex idle so trust is asked up front. `maestro-template` v0.4.1 (eb57e7f) pins it.

- Branch `test/interactive-parallel` (not pushed): stub test of interactive parallel mode; interactive calls fail fast on an app's usage limit; ADR-0014 amendment. The real fix-loop test was inconclusive (Claude did everything in round 1; Codex then hit its usage limit until 19:07).

- Released v0.4.2 (a1b4481, PR #5): interactive calls fail fast on an app's usage limit; parallel-mode stub test. `maestro-template` v0.4.2 pins it. An external review prompt (fresh GitHub clone at v0.4.2, read-only, no model calls) was given to the human.

- Branch `fix/gemini-review` (not pushed, 10 commits): fixes from the independent Gemini review of v0.4.2 and two Codex passes over them. ADR-0015 (which findings need action; failed checks go back to the lead) and ADR-0016 (the lead prompt carries its packet). Open: sandbox findings F-01 (interactive Codex reviewer can write `~/.codex`) and F-04 (reviewers can read the home dir and reach the network); smaller items F-14, F-15, F-17, F-19, F-20, F-21, F-22. The Gemini report is `docs/report-gemini.md` (untracked, keep it out of git).

- Step 4 on the same branch (ADR-0017): reviewers are denied credential folders (even ones made later) and the other provider's settings; the interactive Codex reviewer keeps `~/.codex` but cannot write what later sessions load or run (a denylist: an allowlist kept codex-cli 0.177.4 from starting a thread). Bypass attempts (links, renames, case) are refused in real-seatbelt tests. Real sandboxed interactive Codex review works (13 s). Still open: the network, and the rest of `~/.codex` readable/writable for an interactive Codex reviewer.

- Released v0.4.3 (56e9610, PR #6): the independent-review fixes and the reviewer sandbox. `maestro-template` v0.4.3 pins it (a fresh copy bootstraps it from GitHub; doctor ok, `demo --fake` done). GitHub pre-release pages for both.

- Branch `fix/review-minor` (not pushed), and the same branch in `maestro-template` (its `.gitignore` lists the two private spec paths): the smaller findings F-14, F-15, F-17, F-19, F-20, F-21, F-22. Codex review: 10 findings; fixed the request's task id must match `--task`, Slack waits on an unknown post before matching status words, request records are key-order independent, `start --drive` holds the studio lock until its command starts, login/versioned shell names, one read snapshot in `reviews`. Left as is: a plan resubmitted mid-request can still reject a context request after memory was read (the memory is then not used); `memory_ref` pointing at another frozen file (pre-existing); extras check ignores version constraints (bootstrap installs them from the pin); an identical resubmission of a plan now under budget is refused (upgrade note). Also left as is: when an interactive review times out, its packet dir is still removed, so the pane left open for the human has no working dir (the screen stays readable).

- Released v0.4.4 (73de6ed, PR #7; template PR #1): the smaller independent-review fixes. `maestro-template` v0.4.4 pins it (a fresh copy bootstraps it from GitHub; doctor ok, `demo --fake` done). GitHub pre-release pages for both.

- The real interactive fix loop ran to `done` (wordtools scratch project, r-4533afd98b0b): a failed check and a `major` review finding each sent a typed fix into the running Codex session. It found four problems, fixed on branch `fix/interactive-submit` (not pushed): typed messages taken as a paste, the Claude reviewer's `--add-dir` prompt, trusting `maestro-studio/` once, review notes invisible to `drive`. The human trusted `/private/tmp/maestro-studio` in Claude Code.

Codex review of `fix/interactive-submit`: 9 findings, 7 fixed and verified in a real run (r-c3fa588f8e12, 6 calls, no failure). Left: the Claude reviewer's prompt copy is a dotfile in its packet dir that the manifest does not list; review notes repeat after a `drive` restart.

- Released v0.4.5 (d1cdefa, PR #8): fixes from the real interactive fix loop. `maestro-template` v0.4.5 pins it and its README says to trust `maestro-studio/` once (a fresh copy bootstraps it from GitHub; doctor ok, `demo --fake` done). GitHub pre-release pages for both.

- v0.4.5 review fixes (merged in PR #9, 123ce94; not released): ADR-0018 (P0-1…P0-5, P1-1, P1-2), ADR-0019 (P1-3), result.md (P1-4), Studio S1–S4 (ADR-0014 amendment). New modules `autopilot.py`, `workers.py`, `result_report.py`. Acceptance tests `tests/test_acceptance_*.py` (R01–R15, integration A/B/C) and the S1–S4 tests pass; the review doc stays git-ignored (`.gitignore` `/docs/Maestro_v0.4.5_Review_KO.md`). Real: mode C demo with overlapping lead calls (4 calls). Real Slack (2026-12-21, `tests/test_slack_live_checkpoint.py`): a phone answer alone finished a parked canary run with one "작업 재개" and one completion message; the test first found a duplicate completion message (autopilot + `reporting` final), fixed in the ADR-0018 amendment. Not yet real: worker delegation, the Claude-lead / Codex-reviewer interactive fix loop. Both open items of the previous entry (prompt copy, repeated notes) are fixed. The template pin needs a bump after the next release.

- Slack as a conversation with Neon (ADR-0020, 2026-12-21): `neon_chat.py`; opt-in `[slack] voice = "human_interface"`. Neon voices every notice (runtime text if Neon fails, invents a number/id/SHA, or takes over 120 s), answers free text, and its confident reading of an answer is applied through `questions.apply_answer`. Real Slack + real Neon passed (`tests/test_slack_live_neon.py`, 4 Neon calls, no lead run). Not yet: the template does not set `voice`; no chat commands (start/cancel); one worker thread.

- Slack + Neon, continued (2026-12-22, branch `slack-neon-conversation`, local, not pushed): amendment 6 switched to "Neon proposes, the person's click decides"; amendments 7–9 fixed the confirm-button path, took back two conveniences (threads bound to proposals, a `--once` drain), and made free answers click-confirmed too. 1131 tests pass. Real Slack + Neon passed on 4fc165c. The human chose to stop with the ninth re-review's items recorded as known limits (ADR-0020 last section). The focused follow-up branch should start with N81/N82: with voice on, decide only by clicks, and handle a message with the voice setting stored at receipt.

- 0.5.0 preparation (2026-12-22, branch `worktree-context-priority`, not pushed): context selection (ADR-0021), conditional state/handoff duties in `AGENTS.md`, version 0.5.0 and changelog for everything since 0.4.5. `maestro-template` branch `docs/progressive-agents` (not pushed): guides per situation, and a pin to this branch's head. The pin holds only if this branch reaches `main` with a merge commit (not squash or rebase); otherwise rerun `scripts/p9/set_pin.py`. The template must not be merged before the runtime is pushed: its guides use the structured `open_questions` form, which 0.4.5 refuses. After the release, still open from before: a real canary task with `integration.delegate` on, and N81/N82 of ADR-0020.

- Codex review of that work (1 call): 18 findings, all fixed or answered (TEST_RESULTS); the template pin was moved to the fixed head.

- Released v0.5.0 (c2148ec, PR #12): context selection, conditional state/handoff duties, everything since 0.4.5. `maestro-template` v0.5.0 (PR #2) pins it and splits `AGENTS.md` into situation guides. A fresh copy installs it from GitHub; GitHub pre-release pages for both. Context selection has no real-model run yet.

**Next action:** Run a real canary task with `integration.delegate` on, whose lead writes one `maestro-delegate.json` request (one worker, effort low), and check in the same run that the lead's context packet holds the relevant decision and knowledge and names what it left out.
