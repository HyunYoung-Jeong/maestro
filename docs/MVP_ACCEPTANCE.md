# MVP acceptance checklist

The spec's MVP acceptance criteria (orchestration spec §7), each with its evidence and label: **real** (installed CLI or service), **fake** (fake adapter, fixture or stub CLI), **unverified**. Details are in `docs/TEST_RESULTS.md` and the ADRs. Updated 2026-12-20 (v0.4.5 review fixes).

| Criterion | Status | Evidence |
|---|---|---|
| Implementation and review in both directions (A: Claude → Codex review, B: Codex → Claude review) | **real** | `maestro demo --real` A and B `done`, reviewed SHA = final SHA (P5, rerun in P7); template-derived `app` (A) and `numexp` (B) `done` in P9 |
| Parallel integration (mode C) | **real** (lead calls run at the same time: real demo r-c6a380e591b1, 2026-12-20) | `demo --real --execution parallel` `done` twice in P9 (4 calls each: two leads, cross reviews), reviewed SHA = final SHA; integration, worker scope checks and two-pass blind review: fake (P7) |
| Role-based routing and specialist jobs | **real** | Neon (question classification, report drafts), Carbon (advice, document), Hydrogen (ops, fallback) on real agy; every `probe_p8.py` step passed (P8, ADR-0009) |
| Korean academic writing: evidence and review gate | **real gate / unverified quality** | Document gate (claims bound to input hashes, two independent reviews by different adapters) passed with real Claude + Codex on a canary document (P8). Korean manuscript quality (blind human rubric) is **unverified** |
| Slack decision, then resume | **real round trip / fake end-to-end** | Question on a phone DM, thread reply answered, button decision, exactly-once resume, `status` (`tests/test_slack_live.py`, 2 runs). Since v0.4.5 review: a parked run asks its own checkpoint question, and the Slack answer alone finishes the run through the autopilot with received/resumed/done messages kept apart (R03/R04/R11, integration B; fake transport, real detached drives). On real Slack: **unverified**. Disconnect/redelivery and rate limits only on fakes |
| A new project reproduces | **real** | `maestro-template` on GitHub, pinned to `maestro` f446044; real install, upgrade, rollback and permission diagnosis (`scripts/p9/package_upgrade_real.py`); two derived repos bootstrapped from GitHub and finished a real task each (`scripts/p9/eval_projects.py`) |
| Package upgrade acceptance test | **fake + real** | Offline test with two derived repos and different pins, upgrade/rollback, wrong pin/schema diagnosis, `--dev`/`--release`, unreadable URL (fake, `tests/test_p9_template.py`); real GitHub install/upgrade/rollback (real) |
| FileMemoryProvider | **fake** (real SQLite FTS5) | Contract suite × 3 tokenizer configs, Korean search (P3) |
| Long-term context restore | **fake** | Decisions and handoffs read from the run's base commit, context routing L0–L3 (P2–P4) |
| Context permissions | **fake** | Grants, secret-scoped sources, packet redaction (P2–P4, P8) |
| Basic and risk-based review gates | **fake + real** | Independent review slot on every real run (real); `review-policy.yaml` risk → slots, dual-perspective, two-pass blind (fake, P7); reviewer OS isolation (real canary probes, P7/P8) |

## Out of MVP scope
Memory extension (M2 hierarchical search, M5 comparison harness) moved to the optional P10 (IMPLEMENTATION_PLAN §7.3); M3, M4, SABER and modes D/E are out of scope.

## Known gaps before a release
- Slack disconnect mid-run and event redelivery on real Slack; iTerm2 `-CC` GUI; a scheduler that calls `reporting.tick`.
- Gemini roles above effort `low`; model comparisons with repeated samples (the evaluation above is one task per mode).
- Codex and agy report no cost and agy no observed model.
- Accepted limits listed in ADR-0008, ADR-0009 and ADR-0010.
