# Current State

_Derived summary. Last updated 2026-12-22._

| Phase | Status |
|---|---|
| P0 repo init + docs | **done** (ADR-0001) |
| P1 CLI probes + Step 1 manual baseline | **done**: support matrix and adapter rules in ADR-0002 (real) |
| P2 core runtime + memory-interface | **done**: 99 tests (fake), CLI new/attach/submit/status, review fixes, ADR-0003 provisional interpretations |
| P3 FileMemoryProvider | **done**: 139 tests (3.12/3.14), Codex review fixes, ADR-0004 |
| P4 orchestration + context routing + A/B | **done (fake)**: 244 tests, `flow demo --fake` A and B pass from a fresh clone, Codex review fixes, ADR-0005. Real adapters unverified |
| P5 real adapters + doctor | **done (real)**: A and B finish on real Claude/Codex CLIs; 285 tests; ADR-0006 |
| P6 HITL (question box, fake Slack, terminal) | **done (fake)**: 362 tests; ADR-0007; Codex review (30 findings) fixed |
| P7 mode C + risk-based review + reviewer OS isolation | **done (fake; isolation real)**: 532 tests; ADR-0008; 4 Codex reviews, all findings fixed or accepted |
| P8 Gemini roles (Neon, Carbon, Hydrogen via agy) | **done (real)**: every probe step passed on real agy/Claude/Codex; 673 tests; ADR-0009; 3 Codex reviews, all findings fixed or accepted |
| P9 maestro-template + evaluation | **done (real)**: template on GitHub pinned to f446044; real install/upgrade/rollback; real mode C; two template-derived projects finished real tasks; `flow drive`, `metrics.json`; 768 tests; ADR-0010; MVP checklist in `docs/MVP_ACCEPTANCE.md` |
| v0.4.3 | independent-review fixes, ADR-0015/0016/0017 (reviewer sandbox) (PR #6) |
| v0.4.4 | the smaller independent-review findings (PR #7) |
| v0.4.5 | fixes from the first real interactive fix loop (PR #8) |
| Release | **v0.4.2** (usage-limit fail-fast; parallel-mode test); v0.4.1 (studio guards: menus, trust up front); v0.4.0 (studio); v0.3.x live panes; **v0.2.0** (real Slack, state schema v3; template: agent initialization guide, `[runtime] extras`) on both repos with GitHub Release pages (pre-release); v0.1.1 and v0.1.0 before it |
| P10 Memory extension (M2, M5) | **done (fake + local measurement)**: Tree provider passes the API v1 contract; M5 harness; Codex review (20 findings) fixed; the tree does not beat File on the benchmark, File stays default (`docs/benchmarks/p10/`) |
| Live panes | **done (real)**: `maestro tail` + `start --run` show Claude and Codex calls live (ADR-0013); Claude uses stream-json. Merged (PR #1) and released in v0.3.0. v0.3.1 (PR #2): one tmux window per run, so `start --run` never shows stale panes; `maestro-template` v0.3.1 pins it |
| v0.4.5 review fixes (merged in PR #9, released in v0.5.0) | **done (fake; P1-1 and P0-2 on Slack real)**: P0-1 context delivery, P0-2 checkpoint questions + autopilot continuations (Slack answer alone finishes a run; real Slack test passed 2026-12-21, one completion message), P0-3 recovery from failed checks incl. mode C, P0-4 structured `open_questions`, P0-5 accepted≠fixed / disputes / user rulings (ADR-0018); P1-1 parallel mode C lead calls (real demo overlap 0→9.8 s / 0→15.1 s), P1-2 runtime-managed workers (fake), P1-3 `plan.specialist_jobs` (ADR-0019), P1-4 `result.md`; Studio S1–S4 submit guard (ADR-0014 amendment). Acceptance tests R01–R15, S1–S4, integration A/B/C |
| Slack as a conversation with Neon (opt-in `[slack] voice`) | **done (fake + real), released in v0.5.0**: ADR-0020 with amendments 1–9. Neon writes every Slack message and answers free text from the run records. A confident reading of an answer becomes a proposal with one confirm button under its question; only the person's click decides. Real Slack + real Neon tests passed (latest r-04eaf1296258). 10 Codex re-reviews; open items recorded as known limits in ADR-0020 (N81: an exact option reply still decides at once with voice on; N82: voice is read at handling time) |
| Context selection (ADR-0021) | **done (fake), released in v0.5.0 (PR #12)**: one item per document, optional documents ranked by reference, relevance, topic and recency; Codex review (18 findings) fixed; no real-model run yet |
| 0.5.0 | **released** (c2148ec, PR #12; GitHub pre-release). `maestro-template` v0.5.0 (PR #2) pins it, with `AGENTS.md` split into situation guides; a fresh copy installs it from GitHub (real), template CI passed |
| Studio + interactive controller | **done (real), released in v0.4.0** (PR #3): ADR-0014 (+ amendment). `start --studio` (agy conductor, Claude Code and Codex apps, console); tasks with `controller: interactive` run lead and reviews in the real apps. Real demo `done` in round 1 after one fix found by the first real run; Codex review (8 findings) fixed; 747 tests. `maestro-template` v0.4.0 pins it and adds the conductor section to `AGENTS.md`. agy as conductor drove a whole real run (request → brief/plan → approval → submit → drive → done) |
| Research R1: check outputs and metrics (ADR-0022) | **done (fake)**, branch `research/r1-check-outputs`, not released: `[checks.<id>] outputs = true` gives a check `MAESTRO_OUTPUT_DIR` outside the tree; output files are hashed, `metrics.json` is validated and shown to reviewers in `evidence/checks.json` and in `result.md`; a passed validation is reused after an interrupted drive. Codex review (11 findings) fixed |

**Code:** `src/maestro/` (runtime core), `packages/memory-interface/` (API v1 + fake + contract suite), `packages/semantic-memory/` (FileMemoryProvider), `scripts/step0/`. Dev env: `.venv` (Python 3.12) with `pip install -e . -e packages/memory-interface -e packages/semantic-memory`. **Remote:** `origin` on GitHub (push needs approval each time; everything through P9 pushed; `maestro-template` on GitHub).

**Still unverified:** native sub-agents inside a lead CLI (only runtime-managed workers are observed; real worker delegation not yet run), interactive runs in `parallel` mode on real apps, Agent Teams panes, Neon/Carbon/Hydrogen above effort low, network denial as a sandbox property, Slack disconnect/redelivery (the Slack round trip itself is real, ADR-0011).
