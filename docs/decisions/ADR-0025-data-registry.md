# ADR-0025: Data registry

- Status: accepted (2026-12-22, approved by the human as part of the research extension, step R3)
- Scope: a new optional file `orchestration/data.toml`, a `data` key on `[checks.<id>]`, the frozen `data-vN.json`, check results, the lead's check finding, reviewer packets, and `flow data`. Without the file and the key nothing changes (no frozen file, the same check snapshot hash).

## Problem
Input data lives outside git. Nothing recorded which data a result came from, and nothing stopped sensitive data from reaching a model through a check's log or output.

## Decision
1. **Registry.** `[data.<id>]` (`id` matches `[a-z][a-z0-9_]{0,31}`) has exactly `path` (absolute, or relative to the project root), `sha256` and `sensitivity` (`public` or `private`). The digest of a file is its sha256; of a directory, the sha256 of the canonical JSON list of `[relative path, sha256]` of its regular files, sorted; a link or special file inside a registered directory is refused (`data_unreadable`). `./dev/flow data --hash PATH` prints a digest; `./dev/flow data` lists each entry with its current digest.
2. **Use.** `data = ["<id>", ...]` on a check names what it reads. The runtime passes each path as `MAESTRO_DATA_<ID>` (upper case).
3. **Frozen at submit.** If any plan check uses data, `submit` writes `data-vN.json` with those entries, after refusing an unknown id (`invalid_plan`), a digest that differs from the registered one (`data_changed`) and private data that git tracks (`data_tracked`). The frozen entries are part of the check snapshot, so they are in its hash: validations and mode C ready records are reused only for the same data.
4. **Before and after each check.** The digests are taken again before the check runs: a difference makes it `not_run` with reason `data_changed` (and the current digest). That is not a fixable failure: the lead cannot fix the data, so the run stops for a person. After the check (all replicates of a reproduce check), a difference fails it with reason `data_modified`. The result records `data: [{id, sha256, sensitivity}]`.
5. **Private data reaches no model except through metrics.** A check that read private data is marked `private_data`; the lead's `CHECKS` finding then carries "(log withheld: the check read private data)" instead of the log tail. Output bodies never enter a packet anyway (ADR-0022); reviewers see the result record (metrics, output names and hashes). A reviewer packet whose candidate changes a file under a registered project-relative path is blocked (`registered_data_in_diff`, like a secret file), because the diff would carry the content.
6. **Hash cache.** File digests are cached in `.maestro/data-hash-cache.json` by (real path, size, mtime_ns); a cache that cannot be read or written only costs time.

## Checked before building (plan item "unverified" 2)
Leads do not need the data: they write code and never run it (Claude leads have no Bash; Codex leads run in their worktree), and the runtime runs the checks. So data is given to checks only. Whether a lead could still write to the data was not tested with real CLIs: Claude's `acceptEdits` covers its working directory, and Codex `workspace-write` allows writes only in its workspace, but neither was probed against a path outside the worktree (**unverified**). The registry does not depend on it: the digest is checked before every check, so data changed by anyone (a lead, a person, a check) is caught before it is used, and a check that changes data fails.

## Consequences
- Private data must stay out of git and out of any file a lead writes; the runtime refuses tracked private data at submit and blocks review packets that touch registered paths, but it cannot read a model's mind: a lead could still hard-code a value it was told.
- A check's metrics are the deliberate channel out of private data. Choosing metrics that do not leak individual records is the project's job.
- Hashing large data costs time once per change; the cache makes unchanged data cheap.

## Independent review
Codex reviewed the change (15 findings: 6 P1, 7 P2, 2 P3); all were reproduced and fixed, with 14 regression tests that fail on the reviewed version. Changes to the decision above:
- `data-vN.json` is read against its recorded artifact hash, like the other frozen inputs; an edited or missing file stops the run (`artifact_missing`). Before, editing it could turn private data public.
- Private data is refused when git tracks it in the index **or in the run's base commit** (the lead worktrees start there), compared case-blind (one file on a case-insensitive volume), without pathspecs, and failing closed when git fails.
- Registrations that overlap (same file, or one inside the other) must have the same sensitivity, so a public entry cannot read private data.
- A check's registered data is checked between replicates too; data changed by one replicate ends the series and fails the check `data_modified`.
- The hash cache key adds device, inode and ctime, so a same-size replacement with a restored mtime is hashed again; a damaged cache is a miss.
- Every registered path in the project, from today's registry and the frozen one, whether a check reads it or not, and in every spelling (as declared, links resolved), blocks a review packet whose diff touches it.
- A passed validation (or a mode C ready record) is reused only while the data still has its frozen hashes; otherwise the check runs again and stops with `data_changed`. The mode C half has no test of its own (it shares the check with the tested single-lead path).
- Checks never inherit `MAESTRO_DATA_*`, `MAESTRO_REPLICATE` or `MAESTRO_OUTPUT_DIR` from the parent environment.
- The diagnostic of a private check (an invalid metric name, for example) is withheld like its log.
- A non-table check entry, an unreadable `data.toml`: errors, not tracebacks.
