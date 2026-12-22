# ADR-0024: Reproduce checks

- Status: accepted (2026-12-22, approved by the human as part of the research extension, step R4)
- Scope: registered checks (`[checks.<id>]`), building on ADR-0022. A check without the new key behaves as before.

## Problem
Reviewers are read-only and cannot run an experiment again. Whether a result reproduces is the first thing to check about it, and nothing did.

## Decision
1. **`reproduce = { runs = N, tolerance = { <metric> = <abs tolerance> } }`** (optional) in `[checks.<id>]`. `runs` is an integer from 2 to 20; `tolerance` (optional) maps metric names to finite numbers >= 0; no other keys. It needs `outputs = true`, because the compared numbers are the replicates' `metrics.json`. A wrong table makes the check `not_run` with the reason.
2. **The runtime runs the command N times**, one after the other in the same frozen checkout, each with its own log and output directory, and passes `MAESTRO_REPLICATE=1..N`. The command decides what that means (a seed offset, or nothing: a deterministic analysis must give the same numbers). A replicate that fails or cannot run ends the series; the check gets that replicate's status, reason and log.
3. **Comparison.** The `reproduction` table has one row per metric any replicate reported or the tolerance names: its values in replicate order (missing: null), the spread (max - min) when every value is a number, the tolerance and `ok`. A metric with a tolerance must be reported by every replicate: numbers within the tolerance, strings identical. A metric without one is recorded only (`ok: null`). If any `ok` is false, the check is `failed` with reason `not_reproducible` and a short `reproduce_problem` ("rmse spread 0.02 > tolerance 1e-09").
4. **The record** is the first replicate's (or the first failed one's), with `replicates` (each replicate's status, log, outputs and metrics) and `reproduction`. Reviewers see all of it in `evidence/checks.json`.
5. **The lead can fix it.** `not_reproducible` is a failed registered check, so `reviews._fixable` holds: the lead's next call carries the `CHECKS` finding with the problem text (screened for secrets and canaries like a log, ADR-0022).

## Consequences
- A reproduce check costs N times its run time; `timeout_seconds` applies to each replicate.
- The tolerance is absolute. A relative tolerance is the command's business (report a normalised metric).
- Replicates run in one process tree, one checkout and one machine: this shows determinism and seed robustness, not independence from the environment. Independent replication (plan mode D) stays out of scope.

## Independent review
Codex reviewed the change (9 findings: 1 P1, 4 P2, 4 P3); all were reproduced and fixed, 8 with a regression test that fails on the reviewed version (the ninth was a test that inherited `MAESTRO_REPLICATE`). Changes to the decision above:
- The checkout is checked after every replicate, not only after the series: a replicate that changes it ends the series and the check records `tree_modified` (P1: replicate 1 could change an input and replicate 2 restore it).
- Spreads are computed exactly on the metrics as written (a float's shortest form, integers exact), so `0.53 - 0.51` is within a tolerance of `0.02` and `2^53` and `2^53 + 1` differ. A spread no float can hold is recorded as its decimal string; a failed row carries `spread_exact`, which the diagnostic quotes. Tolerances may be integers of any size.
- A timed-out run keeps what it printed as its log (with a hash); its outputs are not hashed.
- Replicates omit their metrics (the reproduction table holds them), and `checks.json` is compact when a check has replicates; without replicates it is unchanged.
- A TOML date or time in any check's settings is passed on as text, so the check's validation refuses it (`not_run`) instead of the snapshot hash failing.
