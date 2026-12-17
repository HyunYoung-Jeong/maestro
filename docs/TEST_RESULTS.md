# Test Results

Each entry lists date, commit, command, and the result labelled **real** (installed CLI or service), **fake** (fake adapter or fixture), or **unverified**.

| Date | Phase | Check | Kind | Result |
|---|---|---|---|---|
| 2026-12-16 | P0 | `git check-ignore -v` on both private spec paths | real | pass: both ignored by `.gitignore` lines 2–3 |
| 2026-12-16 | P0 | `git ls-files` contains no private spec | real | pass |
| 2026-12-16 | pre-P1 | SQLite 3.53.4 FTS5 + `trigram` tokenizer (`python3`) | real | pass |
| 2026-12-16 | P1 | Headless structured output + session id + resume (claude, codex, agy) | real | pass ×3 |
| 2026-12-16 | P1 | Reviewer isolation: global and project instruction canaries | real | claude pass (`--safe-mode` combo); codex pass only with temp `CODEX_HOME` (`--ignore-user-config` alone fails); agy: no global files, project files always load → packet dir required |
| 2026-12-16 | P1 | Read-only reviewer write/curl attempt (claude, codex, agy) | real | pass ×3 (no file written, curl not run) |
| 2026-12-16 | P1 | agy `--model *-low --effort high` | real | hard error rc=1 → effort via model-ID suffix |
| 2026-12-16 | P1 | Step 1 manual baseline: Claude→Codex review, Codex→Claude review | real | both diffs pass their tests; both reviews `findings: []`; an empty-diff author run was flagged with 2 blocking findings |
| 2026-12-16 | P1 | Claude `--max-budget-usd 0.50` | real | overshoot to $1.26, `error_max_budget_usd`, valid diff still produced |
| 2026-12-16 | P2 | `pytest tests packages/memory-interface` on Python 3.12.13 and 3.14.8 | fake (no model calls) | 99 passed on both |
| 2026-12-16 | P2 | CLI smoke in a temp repo: new → attach-request → submit (draft→specified) → idempotent resubmit → status | real (local CLI) | pass |
| 2026-12-16 | P2 | Independent Codex review (gpt-6.3-astra, high, isolated `CODEX_HOME`, spec-free copy) | real | **incomplete**: the turn was stopped by OpenAI's cyber-safety filter before the final JSON. Its progress messages reported 4 issues, each re-verified and handled below |
| 2026-12-16 | P2 | Review fix: float `brief_version`/`schema_version`/`plan_version` accepted | fake | fixed (ADR-0003 R10); regression test |
| 2026-12-16 | P2 | Review fix: unrecorded files from a failed submit blocked a corrected retry | fake | fixed (R11, writes moved inside the DB transaction); regression test |
| 2026-12-16 | P2 | Review fix: concurrent attach-request logged duplicate events | fake | fixed (check + write + event under `BEGIN IMMEDIATE`); 8-process regression test → 1 event |
| 2026-12-16 | P2 | Review fix: a narrower grant could overwrite and declassify a secret-scoped source | fake | fixed (M8); new contract check `check_cannot_overwrite_forbidden_source`, which fails without the fix |
| 2026-12-16 | P2 | Review claim: a solver-only request returned a research-only required ref | — | by design (ADR-0003 M5), not changed |
| 2026-12-16 | P3 | `pytest tests packages` on Python 3.12.13 and 3.14.8 (contract suite × 3 tokenizer configs + provider tests) | fake (no model calls; real git and SQLite FTS5) | 139 passed on both |
| 2026-12-16 | P3 | MEM-12 Korean search: trigram for ≥3 chars, unicode61 + prefix for 2-char terms, symbol terms trigram-only | real (SQLite 3.53) | pass. Documented miss: a 2-char term inside a longer word (`조건` in `경계조건은`), recorded in the trace |
| 2026-12-16 | P3 | Independent Codex review (gpt-6.3-astra, medium, isolated `CODEX_HOME`, packet with only the two packages) | real | completed: 12 findings. 11 fixed, each with a regression test confirmed to fail on the old code; 1 kept as a recorded divergence (ADR-0004 F6). Spot check: the `git replace` test fails without the fix |
| 2026-12-16 | P4 | `pytest tests packages` on Python 3.12.13 and 3.14.8 | fake (fake adapters and stub CLIs; real git and SQLite) | 244 passed on both |
| 2026-12-16 | P4 | `maestro demo --fake --execution claude_lead` and `codex_lead` from a fresh clone (fresh venv, no spec files, no CLI auth, PATH without claude/codex) | fake | both `done`. The reviewer is the opposite provider, reviewed SHA = final SHA, 2 calls per role (round 1 finds F-01, round 2 is clean) |
| 2026-12-16 | P4 | Independent Codex review of the review loop, CLI and store (gpt-6.3-astra, medium, isolated `CODEX_HOME`, packet of `src/` + `tests/`) | real | completed: 10 findings (7 high). All 10 reproduced and fixed, each with a regression test confirmed to fail on the old code. Spot check: the no-checks test fails without its fix |
| 2026-12-16 | P4 | Real CLI adapters (claude, codex, agy) | unverified | argv/env built only from ADR-0002 options and tested against stub CLIs. Real calls are refused until `effort_map` is configured (ADR-0005 A2); 5 option combinations untested (A4) |
| 2026-12-16 | post-P4 | Contract check `check_ingest_requires_source_commit` on the fake and FileMemoryProvider; full suite on Python 3.12 and 3.14 | fake | pass on both providers (fails against the fake's old behaviour); 246 passed on both Pythons |
| 2026-12-16 | P5 | Five ADR-0005 A4 option combinations (`scripts/step0/probe_p5.py`, canary fixture) | real (7 calls) | 3 work, 2 don't (Claude lead Bash denied; Codex `exec resume` loses the write sandbox). See ADR-0006 |
| 2026-12-16 | P5 | `maestro doctor` | real (local `--version` only, no model calls) | claude 2.1.348, codex 0.177.4, agy 1.5.32 (updated from 1.5.31 since P1), FTS5 trigram available |
| 2026-12-16 | P5 | `maestro demo --real`, mode A (claude_lead → codex_reviewer) | real | `done` in round 1 (2 calls, Claude $0.027; re-run after review fixes $0.029). An earlier run under `~/.claude/` correctly stopped at `needs_decision` (Claude refuses edits there; 4 calls, $0.078) |
| 2026-12-16 | P5 | `maestro demo --real`, mode B (codex_lead → claude_reviewer) | real | `done` in round 1 (2 calls, Claude $0.054; re-run after review fixes $0.031). Codex cost/model unreported |
| 2026-12-16 | P5 | `pytest tests packages` on Python 3.12.13 and 3.14.8 | fake (stub CLIs; real git/SQLite) | 285 passed on both |
| 2026-12-16 | P5 | Independent Codex review of the P5 build | real (1 call) | 11 findings (7 high), all reproduced and fixed with regression tests; spot check: Claude envelope tests fail on the old rule |
| 2026-12-16 | P5 | Real-call budget | — | 20 of ~20 approved used (7 probes, 12 demo calls, 1 review). Reported Claude cost ≈ $0.26 total; Codex unreported |
| 2026-12-16 | P6 | Question box, routing checks, shared apply path, resume-once, waiting per task (spec §7 rows: 질문 세 건 / 되묻기·결정·재개 / 작업별 대기 / 중복·오래된 답·권한) | fake | pass (`tests/test_questions.py`, `tests/test_slack_bridge.py`); spot check: removing the answered-question guard fails 2 tests |
| 2026-12-16 | P6 | Slack bridge: dedup, approver allowlist, redaction, outbox reconcile, disconnect/recover | fake (event fixtures, no token) | pass; real Socket Mode / Web API **unverified** (stub) |
| 2026-12-16 | P6 | Periodic/final reports with a fake clock; `watch --once`; `cancel` | fake | pass (`test_reporting.py`, `test_watch_cancel.py`) |
| 2026-12-16 | P6 | `maestro start` tmux layout | real tmux 3.8a on a private `-L` socket (killed after) + `--dry-run` | pass; iTerm2 `-CC` GUI **unverified** |
| 2026-12-16 | P6 | `pytest tests packages` on Python 3.12 and 3.14 | fake (stub CLIs) | 333 passed on both; fake demos A/B `done` |
| 2026-12-16 | P6 | Independent Codex review (approved: 1 call) | real (1 call) | 30 findings (28 high), all reproduced and fixed; 29 regression tests fail on the old code; spot check: the bot-button test fails when the check is removed |
| 2026-12-16 | P6 | `pytest tests packages` after review fixes, Python 3.12 and 3.14 | fake (stub CLIs) | 362 passed on both; fake demos A/B `done` |
| 2026-12-17 | P7 | Mode C, `flow ready`, integration, delegation/worker checks, review policy, dual-perspective/two-pass blind (spec §7 "두 리드의 동등성과 통합", "Dual-perspective, Two-pass") | fake | pass (`tests/test_p7_*.py`) |
| 2026-12-17 | P7 | Independent Codex reviews (3 completed + 1 blocked by the provider filter and re-run) | real (4 calls) | 32 findings → verification (17 partial, 10 new) → final (20); all fixed except legacy-record migration (accepted). Every regression test fails on the commit before its fix (31 on 50fc7ad, 23 on 9e51931) |
| 2026-12-17 | P7 | Reviewer read isolation probes (canary) | real (8 calls) | Claude `-p` refuses reads outside cwd; Codex `-s read-only` reads anything; Codex nested sandbox fails; Codex `danger-full-access` inside a strict `sandbox-exec` profile reads its packet and is refused the canary and outside writes; Maestro's own profile: both CLIs refused project and sibling canaries |
| 2026-12-17 | P7 | `maestro demo --real` A and B after each change to how reviewers run (3 rounds) | real (12 calls) | all `done` in round 1, reviewed SHA = final SHA; with OS isolation on, every reviewer ran under its profile. Claude cost $0.027–0.050 per run; Codex unreported |
| 2026-12-17 | P7 | `pytest tests packages` on Python 3.12 and 3.14 | fake (stub CLIs; real git, SQLite, tmux, sandbox-exec with /bin/cat) | 532 passed on both; fake demos A, B and mode C `done` |
| 2026-12-17 | P7 | Real mode C run | — | **unverified** (planned for P9) |
| 2026-12-17 | P8 | agy 1.5.32 isolation probes (canary) | real (4 calls) | without OS isolation agy reads anywhere; under Maestro's profile it reads only its own packet, is refused project and sibling canaries, and still returns structured output |
| 2026-12-17 | P8 | `scripts/step0/probe_p8.py` (canary project, no lead calls): Neon document/human routes, Neon report draft, Carbon advice, Carbon document, Claude + Codex document gate, Hydrogen ops, Hydrogen → Neon fallback, agy seatbelt canary | real (61 calls over 8 runs) | all 9 steps passed in one full run on the final code (11 calls, no canary leaks). Earlier runs hit agy flakiness (a 5 min timeout, a model list that failed to load), which recovered on retry. Earlier runs drove fixes: quoted keys and `file://` links in drafts, a 300 s Carbon timeout, `ref#section` citations. One run lost 9 calls to an agy sign-in lapse. Canary leaks: none. Claude gate review cost $0.045; Codex and agy report no cost |
| 2026-12-17 | P8 | Independent Codex reviews (review + 2 checks of the fixes) | real (3 calls) | 36 findings → check 1 (16 partial, 1 not fixed, 15 new) → check 2 (no high; 13 partial edge cases, 3 new medium); all fixed except the limits accepted in ADR-0009 and the ADR-0008 default-allow sandbox. 48 of 49 round-1 tests fail on 98cd789; 37 of 38 round-2 tests fail on 74bce8f (the 38th is a guard); 22 of 22 round-3 tests fail on 898d352 |
| 2026-12-17 | P8 | `pytest tests packages` on Python 3.12 and 3.14 | fake (stub CLIs, including an agy stub) | 673 passed on both; fake demos A, B and mode C `done` |
| 2026-12-17 | P8 | Neon/Carbon/Hydrogen above effort `low`; Carbon `extra` | — | **unverified** (all real P8 calls used `low`; Carbon has no xhigh, so `extra` is `unsupported`) |
| 2026-12-17 | — | Real-call total so far | — | 113 (P1–P5 20; P6 1; P7 24; P8 68 = 61 probe + 3 Codex reviews + 4 isolation probes) |
