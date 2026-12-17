# ADR-0010: P9 template, pinned install, headless drive and metrics

- Status: accepted
- Date: 2026-12-18
- Scope: IMPLEMENTATION_PLAN §7.2 row P9. Builds on ADR-0001 (D1 two repos, C1 naming, C11 pins), ADR-0006 (real demo) and ADR-0008 (mode C, review isolation).

## Template repo (`maestro-template`)
1. Contents: `dev/bootstrap` (POSIX sh trampoline → `python3 -I dev/bootstrap.py`), `dev/flow`, `dev/start`, `orchestration/{config.toml,models.yaml,review-policy.yaml}`, `AGENTS.md`, `CLAUDE.md`, `README.md`, `.gitignore` (`.maestro/`) and a CI workflow. Defaults are safe: `[adapters] mode = "fake"` until the user names real model IDs.
2. The pin is `[runtime]` in `orchestration/config.toml`: `git` (no credentials), `rev` (40 hex; all zeros = unset and refused), `version` (exact), `schemas = {brief = 2, plan = 3}` (integers, exactly those keys).

## Install
3. `dev/bootstrap` installs `maestro-runtime`, `maestro-memory-interface` and `maestro-semantic-memory` from one `git+<url>@<rev>` into a new venv under `.maestro/toolenv.d/`, verifies it there (PEP 610 `direct_url.json` commit and URL, exact version, supported schemas, every module of the three packages importing under `-I`, every RECORD file present), then switches the `.maestro/toolenv` symlink with one `os.replace`. The previous target is pruned only after the new one passes again; an interrupted run is recovered under an exclusive `flock` on `.maestro/bootstrap.lock`.
4. `--dev PATH` (or `MAESTRO_RUNTIME_DEV`) installs the three packages editable into `.maestro/toolenv-dev` the same way; the pin is unchanged. `--release` validates and installs the pin first, then removes the override. `dev/flow` resolves the override or the pin link once and runs `python -I -m maestro.cli`, so the model-edited working tree never reaches `sys.path`.
5. Child processes get a cleaned environment (no `PYTHON*`; only index/proxy/certificate `PIP_*`, relative paths made absolute against the caller's cwd) and a scratch cwd.
6. Errors are classified from fixed git/pip message lists, network first: network (exit 4), permission (3, including git's "could not read from remote repository"), pin (5), other (1). Credentials are redacted everywhere: all URL userinfo, the query and the fragment, parsed per token with `urlsplit`, recursively in structured values. Bootstrap carries the runtime's `redact`/`normalize_url` verbatim (a test compares them).
7. `install.origin()` reports the runtime's source from metadata and git, never from the env var: `pin` (version, redacted URL, commit) or `dev` (path, SHA, dirty, and the line `dev override: <path> @ <SHA>[, dirty]`). `doctor` shows it and checks the project pin (commit, version, URL normalised by scheme, schemas); `status` and every run event carry it. Results made under a dev override are labelled as not release results.
8. Offline tests: a fresh venv has no setuptools and none exists on the machine, so the test "remote" is a copy of the runtime tree whose `pyproject.toml` files use a test-only stdlib PEP 517 backend; dependencies come from wheels repacked from the test interpreter with `PIP_NO_INDEX`. The real setuptools build is exercised only by `scripts/p9/package_upgrade_real.py`.

## Headless drive
9. `flow drive RUN_ID [--max-rounds N] [--retry-failed-lead]` runs a submitted A/B/C run on its configured adapters until `done`, `needs_decision`, `waiting_for_question`, `plan_changed` or another stop. The demo uses it, and real mode C is enabled.
10. One drive per run (non-blocking `flock` on `.maestro/runs/<run>/drive.lock`; a second gets `drive_busy`). The lead-call reservation lives inside `reviews.lead_implement`, in the same `BEGIN IMMEDIATE` transaction as the invocation row: the run must be implementing, on the pinned plan version, the task unblocked, and the slot owed, counting invocations and lead events (so pre-reservation databases and direct calls count). A failed call is never repeated without `--retry-failed-lead`; a successful call whose commit never landed is never retried. Credit is given only after the runtime commit.
11. Findings are answered by the recorded `answer_fixed` policy: each finding is answered "fixed" and goes into the lead's next prompt; events and metrics mark these answers.
12. Detached review workers start with `-I` and get the parent's import path explicitly, minus the cwd and anything inside the project.

## metrics.json
13. Written at every transition to `done`, `cancelled` or `needs_decision` (after commit, in any process; a failure is an event, never an error) and by `flow metrics RUN_ID`. Regenerated from one database snapshot; atomic, ordered writes (event seq, then invocation counts and fingerprint).
14. Fields: first-pass rate (first candidate's own validation and its first complete review, every required phase present), review effect, rework (a new SHA after a finding), human intervention, elapsed vs waiting time, usage and cost per role, per role/model records with latency p50/p95. Anything not measured is `null` with a reason (known-defect recall, false positives, misclassification, human time); partial cost and duration are marked partial with counts.

## Process
Codex reviewed P9 twice: 31 findings (15 high), then a check of the fixes (15 partial, 1 not fixed, 10 new). All are fixed with regression tests except the accepted item below.

## Accepted limits
- The install tests need the template checkout (`MAESTRO_TEMPLATE_DIR` or `../maestro-template`); without it they skip with a clear reason, because the template is a separate repo (ADR-0001 D1).
- `lead_committed` is written after the runtime commit; a process killed between them reports `lead_not_committed` and needs a person's choice.
- Tmux pane titles do not show the dev override yet (doctor, status and events do).
