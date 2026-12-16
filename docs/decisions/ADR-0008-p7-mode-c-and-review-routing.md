# ADR-0008: P7 mode C, risk-based review and reviewer isolation

- Status: accepted
- Date: 2026-12-17
- Scope: IMPLEMENTATION_PLAN §7.2 row P7. Amends ADR-0005 (the R5′ refusal of multi-stage required slots is replaced by real execution).

## Mode C (parallel tasks)
1. One worktree per task. `flow ready ID --task T` records a ready record keyed on (candidate, checks-config hash); a retry with the same inputs reuses it, and only one validation of a candidate runs at a time (pid claim). Ready checks run exactly the hashed config snapshot.
2. The runtime builds the integration (`--no-ff` merges, its own identity) on `refs/heads/maestro/<run>/integration` and verifies every changed tree entry by mode and object against the ready inputs. Integrator additions are committed only inside `integration.owned_paths`. If a task is rewound, the integration is rebuilt from base and the integrator's additions are carried forward as one commit, or the run stops with `integration_rebuild_conflict`.
3. Integration records live at `integration/v<pv>/<cid>/<checks_sha256>.json`; candidate artifacts at `tasks/<task>/candidates/v<pv>/<cid>/`. Older unversioned records are refused (`artifact_missing`); no migration in pre-alpha.
4. `done` (all modes) requires: the branch tip and worktree HEAD equal the reviewed SHA, a clean tree, the same checks hash, and in mode C every task HEAD equal to its ready candidate. Anything else returns the run to rework with `inputs_changed`; a missing worktree is `worktree_missing`, never a `git_error` rollback.

## Runtime commits and scope
5. Every runtime commit (lead and integrator) uses one helper: a temporary `GIT_INDEX_FILE` seeded from HEAD, literal pathspecs of the checked paths only, a tree check, `commit-tree`, then `update-ref <ref> <new> <old>`. The shared index is never used for the commit or reset. Runtime commits don't run git hooks.
6. Scope paths compare exactly. NFC and casefold are used only to make refusals stricter (plan overlap, policy rules, a `case_collision` violation flag), never to widen write scope. A bare path may be a directory, so `pkg/a` overlaps `pkg/a/b.py`. Gitlinks (mode 160000) are always violations; diffs use `--ignore-submodules=none`, `-z` and accept SHA-1 and SHA-256 IDs. Diff file names come from git `-z` output, never from diff text.

## Delegation and workers
7. A child never owns more than its parent. Every worker commit is checked against its first parent, not only the tip. Evidence comes from branch-tip snapshots recorded at `delegate`, `worker_check` and `check_delegations`; reflogs are not used. **Trade-off:** where a commit came from is only knowable from a reflog, so a commit first seen on both a parent and a worker in the same snapshot is held. This blocks a parent that synced its own work into a worker before Maestro observed it; the way out is a delegation covering those paths. The alternative (ties go to the parent) would let an unobserved fast-forwarded worker commit through.
8. Delegations from superseded plans are invalid; their held commits report `delegation_superseded`. Recovery: re-delegate under the current plan and pass `worker_check` (tested end to end).

## Risk-based review
9. `orchestration/review-policy.yaml` (optional; built-in default) maps path rules to risk classes and minimum slots. Validation is strict: unknown keys, wrong types, container values and duplicate keys (merge keys supported, checked recursively) are `invalid_review_policy`. It is frozen per plan version as `review-policy-vN.json` with its hash; a missing or modified frozen policy blocks review and `done`, and queued workers re-verify it before calling a reviewer.
10. Floor: the counterpart lead's independent `initial` review is always required, whatever the policy says. Each required slot needs its own job (bipartite matching, at most 64 slots per class).

## Multi-phase blind review
11. `initial` results are sealed by hash before `reveal`. Reveal shows a slot only its own initial; `reconciliation` sees every earlier result and records one verdict per finding (confirmed / retracted / context_missing / needs_evidence, with grounds; `review-verdicts-v1`). Initial records are immutable. Every artifact read is one read, hashed and parsed from the same bytes (`store.read_frozen`).
12. Each phase starts and resumes once. Every scheduling, validation and delegation step re-checks plan version, round, candidate and sealed bytes inside the transaction that writes. A job's role, reviewer, owner, adapter, config and isolation are frozen at creation (row plus creation event); workers run only from that spec and refuse jobs of cancelled, finished or superseded runs before any call.

## Reviewer isolation
13. Real reviewers run under `/usr/bin/sandbox-exec` with a per-attempt SBPL profile: reads and writes denied under the project root (incl. `.maestro/` and every worktree), the run dir and every `/maestro-packet-` dir anywhere; reads re-allowed for the job's own packet; the attempt's stdout/stderr files allowed (the seatbelt checks writes through inherited fds by path). Paths are realpaths; unsafe characters are refused.
14. Codex's own sandbox can't nest inside another (`sandbox_apply: Operation not permitted`), so under the profile the Codex reviewer runs `-s danger-full-access` while the outer profile denies every write except its temporary `CODEX_HOME` (placed in the system temp dir) and `/dev/null`, `/dev/tty`, `/dev/fd/`. This swap happens only in the adapter and only when the profile is applied.
15. No silent fallback: if the profile can't be applied (not macOS, no `sandbox-exec`, unsafe path) the reviewer call fails with `isolation_unavailable`. `[review] isolation = "os" | "packet_only"` (default `os`), pinned per plan version. agy reviewers are refused under `os` until probed (P8).
16. Verified with real canary probes (claude 2.1.348, codex-cli 0.177.4): both CLIs read their own packet and were refused a project canary and a sibling-packet canary; Codex was refused writes outside its home. Claude in `-p` mode also refuses reads outside its cwd on its own. **Known limits:** other files of the user (e.g. `~/.ssh`) stay readable; macOS only; worker death alone doesn't kill a reviewer CLI (a launcher records its process group before `exec`, and `resume --restart` kills verified groups, waiting up to 120 s for an unrecorded attempt).

## Codex output parsing
17. Only the `final_answer` of the last turn counts, and that turn must be completed; an incomplete last turn is a failure even after an earlier completed one.

## Process note
Four Codex reviews ran on P7 (32 findings; then a verification that found 17 partial fixes and 10 regressions; then 20 more on the final state). One review request was blocked by the provider's cybersecurity filter and was re-run with neutral wording. Schema changes in P7 reach new databases only; recreate `.maestro/` state made before them.
