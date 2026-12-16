# ADR-0005 — P4 orchestration, context and review-loop choices

- Date: 2026-12-16 · Status: **provisional** (same terms as ADR-0003). All P4 results so far are **fake** (fake adapters, stub CLIs); no real model call has gone through these paths.

## Context packets and memory (lane 1)
| # | Choice |
|---|---|
| P1 | Packets are built only from frozen run artifacts plus an optional candidate and memory refs. Packet id = content hash; packets are write-once. A missing mandatory item → `blocked` (never dropped silently) |
| P2 | Secrets: allowlist plus name, pattern and canary checks. A secret in a mandatory item (request, brief, diff) blocks the packet with `secret_detected` and reports only the path; a secret in an optional item excludes just that item. Every symlink is excluded |
| P3 | Reviewer dirs are materialized read-only, with no AGENTS.md/CLAUDE.md/GEMINI.md/MCP config unless explicitly passed as renamed data |
| P4 | Candidate at L0: diff and files are included when a candidate is given; author claims and evidence never are. The caller hides the candidate by not passing it |
| P5 | `orchestration/memory-policy.yaml` selects the provider (file|fake) and gives scopes per role and destinations per provider. Default destinations without a policy: claude and codex only |
| P6 | `[packets] token_budget` (default 24000, chars/4 estimate) and `canaries` live in `orchestration/config.toml` |

## Workspace and decisions (lane 2)
| # | Choice |
|---|---|
| W1 | A worktree's base is pinned in a write-once sidecar `.maestro/worktrees/<run>/<task>.json` |
| W2 | `candidate_id` = sha256(candidate_sha + artifact list sorted by id), per the spec's "final SHA + artifact list" |
| W3 | The decision document format is ours (the spec lists only fields); `supersedes` is a `- supersedes: D-…` line. A missing superseded decision, or one already superseded by another decision, → `decision_pending` |
| W4 | Mid-rebase branches are detected through `rebase-*/head-name`, since `git worktree list` shows them as detached |

## Adapters (lane 3)
| # | Choice |
|---|---|
| A1 | Only ADR-0002-verified options are used. Codex `-o`, `--` and `-s`/`-m` on `exec resume` are **not used** (unverified). A Codex prompt starting with `-` gets one leading space |
| A2 | A real call needs an `effort_map` entry per model (ADR-0001 C8). None is configured yet, so every real role is refused as `unconfigured` |
| A3 | Claude requires `--max-budget-usd`; the runtime still enforces budgets from its own accounting (ADR-0002 rule 2) |
| A4 | Five option combinations are unverified (Claude safe-mode + acceptEdits; the lead tool set lacks Bash; Codex resume sandbox; agy plan/sandbox + json-schema; the leading-space workaround). They go into the next real-probe budget |

## Review loop and CLI (integration)
| # | Choice |
|---|---|
| R1 | Checks are `[checks.<id>] command = [argv]` (+ `timeout_seconds`). A check without a command is `not_run`, which blocks review just like `failed` |
| R2 | Adapters: `[adapters] mode = "fake"` or env `MAESTRO_ADAPTERS=fake`, scenario via `[adapters] scenario` / `MAESTRO_FAKE_SCENARIO`. `[review] wait_seconds` (default 60), `timeout_seconds`, `max_usd` |
| R3 | The reviewer runs in a detached worker (`_run-job`), so `flow review` returns at once. Fake call numbering is stored in the invocations table, so it survives restarts |
| R4 | Job dirs: `reviews/<scope>/<reviewer>/<slot>/<phase>/<job_id>/`. The job id is added so rounds can't collide |
| R5 | Only each required slot's first phase runs; reveal and reconciliation are deferred to the P5+ re-plan |
| R6 | The respond author is the plan's task owner (the calling session isn't authenticated yet). A response for an old plan version, candidate or round is history only |
| R7 | `flow context ID --task` moves `specified → implementing` (the lead has received its packet) |
| R8 | Deferred commands: `doctor`, `start`, `watch`, `ask`, `questions`, `report`, `specialists`, `cancel`, and all of mode C (refused with `mode_not_implemented`) |

## Amendments after the P4 independent review (same day)
| # | Change |
|---|---|
| R1′ | Checks run in a run-owned detached checkout of `candidate_sha` (removed afterwards), and the reviewer packet is built from that same checkout, never from the lead's worktree. A check that changes the checkout records `tree_modified` (failed). A plan with no checks is `not_run` and blocks review |
| R5′ | A required slot with more than one phase is refused at review request (`phase_not_implemented`) instead of silently running only its first phase. Completion needs a done job and a response for every planned required (slot, phase) |
| R9 | Candidates are recorded once and never replaced; "latest" is the highest per-run `seq`. `ready` is only allowed in `implementing` |
| R10 | A review request pins the plan and brief versions it started with and fails with `version_conflict` if they change before its jobs are inserted |
| R11 | Restart, liveness reconciliation and the worker's failure update are conditional on the observed state, pid, attempt and heartbeat, so a replacement worker is never interrupted or duplicated. The fake call number is allocated in the same transaction as the invocation row |
| R12 | Run artifacts (findings included) go through `store.freeze`: the DB record is authoritative and unrecorded leftovers may be replaced (generalizes ADR-0003 R11) |
| R13 | A project decision resolves the run's `needs_decision` once committed, including via `--retry-commit` |
| R14 | Schema change (`candidates.seq`) without a migration: state from earlier dev builds must be deleted. Migrations start with the first tagged release (ADR-0001 C3) |
