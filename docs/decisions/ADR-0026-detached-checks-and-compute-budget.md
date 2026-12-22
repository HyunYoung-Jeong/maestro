# ADR-0026: Detached checks and a compute budget

- Status: accepted (2026-12-22, approved by the human as part of the research extension, step R5)
- Scope: `detached` on `[checks.<id>]`, a new optional `[compute] budget_seconds`, the `approve_compute` decision effect and checkpoint option, `flow cancel`. Without these settings nothing changes.

## Problem
A check runs synchronously inside the drive process (`subprocess.run`, default timeout 600 s). An experiment can take hours; if the drive stops, the check dies with it and runs again from the start. Nothing asked a person before a run started hours of computation.

## Decision
1. **`detached = true`** (boolean, otherwise `not_run`). The check runs in its own directory under the candidate's validation folder, named by a key over the candidate commit, command, check settings (frozen data hashes included, ADR-0025), replicate and data paths. The directory holds the check's own checkout of the candidate, its output folder, its stdout/stderr, `started.json` and, when it ends, `exit.json`. A small wrapper (stdlib, `python -I`) leads a new session, records its process group in the same `pgid` record CLI attempts use (pgid + leader start time), runs the command and writes the exit code.
2. **Reattach.** The drive waits for `exit.json`. A drive that starts while the directory exists reattaches: a recorded leader that still runs is waited for; a finished check is read; a check that is gone without an exit code is dropped and started again. A check whose wrapper died while a drive watched it fails with `detached_lost`. `timeout_seconds` counts wall time from the recorded start, across drives; on timeout the group is killed and the partial log kept (outputs are not hashed). Once read, the directory is renamed, so a later validation of the candidate runs the check again; results and logs stay. The checkout is checked for changes and removed after the check.
3. **Cache key.** Validation reuse (ADR-0022) and mode C ready records already key on the check snapshot hash, which holds the frozen data hashes since ADR-0025. Nothing more was needed.
4. **Compute budget.** `[compute] budget_seconds` (a positive number; the table has only that key, otherwise `invalid_config`). A check whose worst case, `timeout_seconds` times its `reproduce.runs` (ADR-0024), exceeds it is `not_run` with reason `compute_budget` before it runs, and the drive parks the run as `compute_budget_exceeded`. The checkpoint question offers `approve_compute` ("이번 run의 장시간 검사 승인") and hold. The approval is a decision effect recorded like `extra_real_calls` and approves every check of this run. Only the checkpoint answer gives it: `flow decide --file` does not, because a decision file leaves the open checkpoint question in place (a v0.5.0 behaviour for every checkpoint, recorded as an open issue below). In mode C a record that waited only for the approval runs again once the run has it.
5. **Cancel.** `flow cancel` kills every detached check of the run whose recorded leader still runs. A stopped drive does not: that is the point of detaching.

## Not done
- No remote scheduler (out of scope in the plan): a check command that submits a job and waits for it is still a check.
- Only the drive waits. A detached check does not make the drive return early and poll later; a person who stops the drive restarts it to reattach.

## Consequences
- A detached check keeps running when the drive stops; it ends by itself, by its timeout (enforced by the next drive), or by `flow cancel`.
- The approval is per run, not per check: one answer covers every long check of the run, since a person approving one hours-long run of the experiment has decided the budget question for it.

## Independent review
Codex reviewed the change (17 findings: 5 P1, 11 P2, 1 P3); all were reproduced and fixed, 13 with a regression test that fails on the reviewed version (the bounded wait when the group record is missing has none). Changes to the decision above:
- The wrapper starts the command as a child it records (pid and start time); a check counts as running while its leader **or** that command runs, so a command that outlives a killed wrapper is waited for and never started twice. The wrapper refuses to start the command if it could not record its own start time.
- A result that ended after `started_at + timeout_seconds` is a timeout (no outputs hashed), also when it ended while no drive ran. On a timeout the drive kills its own child's group directly and waits at most 10 s.
- `timeout_seconds` must be a positive finite number (`not_run` otherwise): `nan` slipped past the budget and the timeout.
- A drive waiting on a detached check stops it when the run is closed meanwhile (cancelled), and starts no detached check for a closed run. `flow cancel` waits briefly for a wrapper still recording itself, kills only runtime-owned detached records (not an output file named `pgid`), and removes their checkouts, keeping logs. A drive that ends with the run terminal does the same.
- A passed detached result is kept (`record.json`) and reused by any later call with the same key, so a restarted drive resumes a reproduction at the replicate it was on; any other result is read once. A lock per key lets one caller run or read a check while a concurrent one waits and then reuses the passed result.
- Starting a detached check stops a still-running one of the same check under other settings.
- The checkout state is saved (`verify.json`) before the checkout is removed, so a drive that dies while reading a result can finish it later.
- A detached check that changes its checkout adds the same unnamed `tree_modified` record as a synchronous one, and a lost check is `not_run`: neither goes to the lead as a code fix.
- First-pass metrics skip a validation that only waited for compute approval.

## Open issue (not changed here)
In v0.5.0, answering a parked run with `flow decide --file` resolves the park but leaves its checkpoint question open, so the next drive stops at `waiting_for_question`. It affects every checkpoint, not only compute approval; fixing it changes existing behaviour, so it is left for the human to decide.
