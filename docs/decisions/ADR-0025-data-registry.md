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
