# ADR-0026: Detached checks and a compute budget

- Status: accepted (2026-12-22, approved by the human as part of the research extension, step R5)
- Scope: `detached` on `[checks.<id>]`, a new optional `[compute] budget_seconds`, the `approve_compute` decision effect and checkpoint option, `flow cancel`. Without these settings nothing changes.

## Problem
A check runs synchronously inside the drive process (`subprocess.run`, default timeout 600 s). An experiment can take hours; if the drive stops, the check dies with it and runs again from the start. Nothing asked a person before a run started hours of computation.

## Decision
1. **`detached = true`** (boolean, otherwise `not_run`). The check runs in its own directory under the candidate's validation folder, named by a key over the candidate commit, command, check settings (frozen data hashes included, ADR-0025), replicate and data paths. The directory holds the check's own checkout of the candidate, its output folder, its stdout/stderr, `started.json` and, when it ends, `exit.json`. A small wrapper (stdlib, `python -I`) leads a new session, records its process group in the same `pgid` record CLI attempts use (pgid + leader start time), runs the command and writes the exit code.
2. **Reattach.** The drive waits for `exit.json`. A drive that starts while the directory exists reattaches: a recorded leader that still runs is waited for; a finished check is read; a check that is gone without an exit code is dropped and started again. A check whose wrapper died while a drive watched it fails with `detached_lost`. `timeout_seconds` counts wall time from the recorded start, across drives; on timeout the group is killed and the partial log kept (outputs are not hashed). Once read, the directory is renamed, so a later validation of the candidate runs the check again; results and logs stay. The checkout is checked for changes and removed after the check.
3. **Cache key.** Validation reuse (ADR-0022) and mode C ready records already key on the check snapshot hash, which holds the frozen data hashes since ADR-0025. Nothing more was needed.
4. **Compute budget.** `[compute] budget_seconds` (a positive number; the table has only that key, otherwise `invalid_config`). A check whose worst case, `timeout_seconds` times its `reproduce.runs` (ADR-0024), exceeds it is `not_run` with reason `compute_budget` before it runs, and the drive parks the run as `compute_budget_exceeded`. The checkpoint question offers `approve_compute` ("이번 run의 장시간 검사 승인") and hold. The approval is a decision effect recorded like `extra_real_calls`, approves every check of this run, and is also accepted by `flow decide` as `approve_compute: 1`. In mode C it lets the parked task's check run again, like `retry`.
5. **Cancel.** `flow cancel` kills every detached check of the run whose recorded leader still runs. A stopped drive does not: that is the point of detaching.

## Not done
- No remote scheduler (out of scope in the plan): a check command that submits a job and waits for it is still a check.
- Only the drive waits. A detached check does not make the drive return early and poll later; a person who stops the drive restarts it to reattach.

## Consequences
- A detached check keeps running when the drive stops; it ends by itself, by its timeout (enforced by the next drive), or by `flow cancel`.
- The approval is per run, not per check: one answer covers every long check of the run, since a person approving one hours-long run of the experiment has decided the budget question for it.
