# ADR-0022: Check output files and metrics

- Status: accepted (2026-12-22, approved by the human as part of the research extension, step R1)
- Scope: registered checks (`[checks.<id>]`), their results in `validations` and mode C ready records, the reviewer's `evidence/checks.json`, `result.md`. A check without the new key behaves exactly as in v0.5.0.

## Problem
A check leaves only an exit code and a log. A check that writes into the tree fails with `tree_modified`, and packets leave binary files out. An experiment's numbers and figures had nowhere to go as evidence.

## Decision
1. **`outputs = true`** in `[checks.<id>]` (optional, boolean; anything else makes the check `not_run`). Before such a check runs, the runtime creates `.maestro/runs/<run>/validations/<candidate>/<check>-<8 hex>-out/` and passes its absolute path as `MAESTRO_OUTPUT_DIR`. It is outside the frozen checkout, so "the tree is unchanged after the checks" still holds. The directory name carries the same random tag as the check's log, so a re-run of the same candidate (a `retry`, changed check config) never sees an earlier run's files.
2. **Outputs are hashed.** After the check, every regular file in that directory is recorded in the check result as `outputs: [{path, sha256, bytes}]` (path relative to the directory, sorted), with `outputs_dir` relative to the run directory. Links are neither followed nor read.
3. **`metrics.json`** in that directory, if it is a regular file, must be a flat JSON object of at most 200 entries, each name matching `^[A-Za-z_][A-Za-z0-9_]{0,63}$` and each value a finite number or a string of at most 200 characters, in at most 64 KiB. It is recorded as `metrics`. Otherwise the result records `metrics_problem` and a check that exited 0 is `failed` with reason `invalid_metrics`. That is a fixable failure (`reviews._fixable`): the lead's next call carries it as the `CHECKS` finding, including the problem.
4. **The reviewer sees the numbers, not the files.** The check results already go into the packet as `evidence/checks.json`; with this change they carry `metrics` and the output list (names, hashes, sizes). No output body enters a packet. The packet's secret scan applies to that text as before.
5. **Reuse.** Results are stored where they were: the `validations` row of the candidate (A/B) and the ready record keyed by task, candidate and check-config hash (C). A restarted `drive` or a repeated request reuses them; nothing runs twice.
6. **Recording provenance is the check's job.** Lock file hashes, seeds and platform go into `metrics.json` if the project wants them; the runtime does not collect them.
7. `result.md` lists each final check's metrics and the number of output files next to its validation evidence.

## Checked before building (plan item "unverified" 1 and 3)
- **A task with no code change cannot pass** (fake run): a lead call that changes no file stops the run with `lead_no_changes` (`decision_required`). This guard stays: a no-change call must not buy another review. So an analysis task is code: the lead writes the analysis script (and its ledger entry), and the check runs it. The research profile's guide says so (T1).
- **A document can cite a metric** (fake test): a `task:<T>` input of a document job holds the validation results, and `specialists.section_text` resolves `validation.results.<i>.metrics.<name>`. Metric names cannot contain dots, so every metric has such a path.

## Consequences
- An output directory is kept with the run; the runtime never prunes it. Large outputs cost disk under `.maestro/runs/`.
- Outputs of a check that timed out are not hashed (the result is `failed`, reason `timeout`, as before).
- A figure cannot be reviewed by a model: only its name and hash are. A project that wants a figure checked turns the property into a number in `metrics.json`.
