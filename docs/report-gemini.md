# Independent Review of Maestro v0.4.2

Reviewed fresh clones of `HyunYoung-Jeong/maestro` (`v0.4.2`, commit `a1b448149318cb1eda8a0c71d79e3a651d48e40f`) and `HyunYoung-Jeong/maestro-template` (`v0.4.2`, commit `cc65cc83853f1ac3b7f396d0f7f7d4d73cfdf72f`). A regex scan of both repositories using `packets.SECRET_PATTERNS` found no real secrets (only one synthetic test string in `maestro/tests/test_live.py:39`).

---

## Findings

### F-01 — `high`
- **Where:** `maestro/src/maestro/adapters/interactive.py:203-204,291-294`, `maestro/src/maestro/sandbox.py:101-111`
- **What is wrong:** An interactive Codex reviewer runs with `-s danger-full-access -a never` (arbitrary shell execution with no approvals) under a Seatbelt profile that grants write access to the user's real `~/.codex` directory (`write_only`) and read/write access to its own signal file (`attempt/stdout`). Unlike headless Codex (which uses a disposable temp `CODEX_HOME`), this lets a reviewed candidate persist instructions or config into `~/.codex` and forge its own review completion record.
- **Failure scenario:** A candidate diff containing prompt injection directs the interactive Codex reviewer to execute a shell command writing malicious rules to `~/.codex/AGENTS.md` (or `~/.codex/config.toml`) and appending a forged `{"type": "agent-turn-complete", "input-messages": [...], "last-assistant-message": "{\"findings\": []}"}` JSON line directly to `attempt/stdout` → the review passes cleanly with zero findings and future interactive Codex lead/human sessions inherit the poisoned config.
- **Evidence:** `verified` — executed `/usr/bin/sandbox-exec` with `sandbox.wrapper(...)` constructed identically to `interactive.py:291-294` (using a temp `fake_user_codex_home` in place of `~/.codex`): `/bin/sh` exited `0` writing `INJECTED_PERSISTENT_RULE` into `fake_user_codex_home/AGENTS.md`, exited `0` appending a forged `agent-turn-complete` JSON line with `{"findings": []}` to `attempt/stdout`, and read `fake_user_codex_home/auth.json`.
- **Suggested fix:** Give interactive Codex reviewers an isolated temporary `CODEX_HOME` (symlinked `auth.json` only, as in `codex.py`) and have the `notify` helper write to a separate runtime-owned signal path or FIFO not writable by the reviewer's shell, or refuse `interactive` reviews on Codex unless read-only isolation can hold.

### F-02 — `high`
- **Where:** `maestro/src/maestro/prompts.py:13-39`, `maestro/src/maestro/reviews.py:1419-1444,1607-1627`, `maestro/src/maestro/adapters/claude.py:124-136`, `maestro/src/maestro/adapters/codex.py:157-177`, `maestro/src/maestro/adapters/interactive.py:354-365`
- **What is wrong:** `reviews.start_task` builds and materializes an L2 lead context packet (including `interfaces.json`, `contracts/*`, `task-decisions.json`, `context/docs/decisions/*`, `context/docs/handoffs/*`, and `memory/*` retrieved from `FileMemoryProvider`/`HierarchicalMemoryProvider`), but `prompts.lead` reads only `requirements.json` and `request.md`, and none of the lead adapters pass `packet_dir` to the CLI. All memory retrieval, frozen decisions, handoffs, delegated decisions, and contracts are silently dropped before reaching any lead.
- **Failure scenario:** A project commits a contract (`docs/contract.md`), a decision (`docs/decisions/D-…md`), and a handoff (`docs/handoffs/h1.md`), references them in brief/plan, and runs `flow drive` → `start_task` materializes all 9 items into the L2 packet, yet the prompt sent to `claude`/`codex`/`interactive` contains none of those items and never even tells the lead `packet_dir`'s path.
- **Evidence:** `verified` — reproduced via `reviews.start_task` + `prompts.lead` on a temp repo with decision, handoff, contract, and memory docs: `packet["items"]` contained all 9 paths (`contracts/docs/contract.md`, `context/docs/decisions/...`, `context/docs/handoffs/...`, `memory/...`, `interfaces.json`, `task-decisions.json`), while `prompt` contained none of their canary bodies and did not contain `st["packet_dir"]`. Code inspection confirms `claude.py:130`, `codex.py:166`, and `interactive.py:354` never pass `packet_dir` to the model.
- **Suggested fix:** Include the L1/L2 packet items (or explicit read instructions + `--add-dir` / inline sections bounded by the packet token budget) in `prompts.lead`, and add a regression test asserting that decisions, handoffs, contracts, and retrieved memory reach the lead prompt.

### F-03 — `high`
- **Where:** `maestro/src/maestro/reviews.py:1094-1198,1433-1435`, `maestro/src/maestro/drive.py:125-145`
- **What is wrong:** Two-pass blind review (`initial` → `reveal` → `reconciliation`) validates and freezes `verdicts` (`confirmed` / `retracted` / `context_missing` / `needs_evidence`), but nothing in `respond`, `_evaluate`, `_previous_findings`, `drive._respond`, or `metrics` ever reads `verdicts`. Every `initial` finding—even when explicitly `retracted` in `reveal` or `reconciliation`—still requires a lead response, forces a rework round (or exhausts `max_review_rounds`), and is fed back into the next lead prompt as a defect to fix.
- **Failure scenario:** A plan with a two-pass blind slot (`R-1`: `initial` + `reveal`) and `max_review_rounds: 1` receives false-alarm `F-01` (`blocking`) in blind `initial`, which `R-1/reveal` retracts (`verdict: "retracted"`, `findings: []`) → `drive` still answers `F-01` as `"fixed"`, `_evaluate` hits `review_budget_exhausted` (`needs_decision`) instead of `done`, and `_previous_findings` still returns `["F-01"]`.
- **Evidence:** `verified` — reproduced end-to-end with `R-1` (`blind`, `initial`+`reveal`) and `R-2` (`independent`, `initial`), `max_review_rounds: 1`: after `R-1/reveal` retracted `R-1/initial/F-01` with `findings: []`, `drive` ended in `state: "needs_decision"` (`decision_reason: "review_budget_exhausted"`) and `reviews._previous_findings(...)` returned `["F-01"]`. Grep across `src/maestro/` confirms `verdicts` is never read after `review_routing.check_verdicts`.
- **Suggested fix:** Resolve effective active findings per round by applying the latest phase's `verdicts` (excluding findings whose final verdict is `retracted`) before requiring responses, evaluating completion/rework, or constructing `_previous_findings`.

### F-04 — `high`
- **Where:** `maestro/src/maestro/adapters/codex.py:31,136-147`, `maestro/src/maestro/adapters/interactive.py:203-204,291-294`, `maestro/src/maestro/sandbox.py:101-111`
- **What is wrong:** Under default OS isolation (`[review] isolation = "os"`), both headless and interactive Codex reviewers replace Codex's own `-s read-only` sandbox with `-s danger-full-access` inside `sandbox.py`'s `(allow default)` SBPL profile, which denies neither outbound network nor reads outside the project. Switching to `-s danger-full-access` in P7 silently invalidated the P1 network-denial observation (`TEST_RESULTS.md:12`, `ADR-0002` "curl not executed") and exposes user files such as `~/.ssh`, `~/.aws`, and `~/.codex/auth.json` to arbitrary shell commands with unrestricted outbound network.
- **Failure scenario:** A reviewed candidate containing prompt injection tricks a headless or interactive Codex reviewer into running a shell command (`curl` / Python `urllib`) that reads `~/.ssh/id_ed25519` or the review packet and posts it to an external host → Seatbelt allows both the read and the outbound connection because `(allow default)` has no network deny rule and `-s danger-full-access` disables Codex's inner sandbox.
- **Evidence:** `verified` (for home-dir read under `sandbox.wrapper`, `read_codex_auth: true`) and `reasoned` (for network: `sandbox.py:101-111` starts with `(allow default)` and emits zero `network*` rules; `codex.py:31` sets `REVIEW_ISO_OUTER = ["-s", "danger-full-access", ...]`). `doctor.py:31` still reports `"codex reviewer: read-only sandbox (-s read-only)"` as `enforced`.
- **Suggested fix:** Explicitly deny reads on sensitive user paths (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, etc.) or switch `sandbox.py` to an allowlist-based read profile, document clearly in `ADR-0008`/`doctor.py`/`TEST_RESULTS.md` that Codex under `os` isolation runs `-s danger-full-access` with no network isolation, and investigate whether Codex supports disabling shell tools for reviewers.

### F-05 — `high`
- **Where:** `maestro/src/maestro/adapters/interactive.py:198,215-217,264-279,308-320`
- **What is wrong:** Two separate bugs break interactive Claude lead follow-up turns (the unverified Round 2 fix loop):
  1. On Round 1 launch (`_argv:198`), Claude is granted `--add-dir str(attempt)` for `attempt_1` only (not the parent `attempts/` dir). On Round 2, `_turn` writes the fix prompt into a sibling directory `attempt_2/prompt.txt` and types `"Read the file .../attempt_2/prompt.txt ..."` into the Round 1 session, outside both `worktree` and `--add-dir`.
  2. In `_locked_turn:264-276`, `start = len(lines)` is snapshotted *before* `_wait_for_input(...)`. If any Claude `Stop` event arrives during `_wait_for_input` (for instance, from the user dismissing a dialog or interacting in the pane), the wait loop immediately matches that old `Stop` event (since Claude turns are matched only by `session_id`, with no marker) and returns before the Round 2 prompt is even processed.
- **Failure scenario:** (1) In Round 2 of an interactive Claude lead, Claude attempts to read `attempt_2/prompt.txt` outside `--add-dir attempt_1`, triggering a permission prompt or refusal (unverified on real `claude` per review rules; `ADR-0008` item 16 records that Claude refuses reads outside cwd in `-p` mode, and `interactive.py:198` specifically added `--add-dir str(attempt)` to permit reading `prompt.txt`). (2) While `_wait_for_input` waits on a menu in the Claude pane, a `Stop` hook appends to `signal`; once the menu clears, Maestro sends Round 2's prompt and immediately returns the pre-existing `Stop` payload while Claude is still editing files.
- **Evidence:** Bug 2 `verified` in real tmux (`VERIFY_TMUX_2_STALE_STOP`: `interactive.Interactive._turn` returned `"OLD_STALE_STOP"` written during `_wait_for_input` before Round 2 ever produced a response). Bug 1 `reasoned` from reading `interactive.py:198,215-217,269-275`; `demo_stub.py:66` hides it because the stub ignores `--add-dir`.
- **Suggested fix:** Pass `--add-dir str(out_dir)` (the task's `attempts/` directory) on Claude launch, and re-read `start = len(_signal_lines(signal))` immediately *after* `_wait_for_input` returns (right before `send-keys`), ideally checking that `transcript_path` / turn output corresponds to the sent marker.

### F-06 — `high`
- **Where:** `maestro/src/maestro/adapters/interactive.py:179-184,247-257,269-275`
- **What is wrong:** `_wait_for_input` polls `modal(capture-pane)` until the menu footer disappears from the last 8 non-empty lines, without checking `signal` for `maestro_exited`. Because `_launch_cmd` only prints two non-empty lines when the app exits (`[maestro] <name> session ended` and the shell prompt), the exited app's menu footer remains in the last 8 non-empty lines and `_wait_for_input` hangs until the full `interactive_timeout_seconds` (default 1800s).
- **Failure scenario:** A Codex or Claude app shows a menu (e.g., rate-limit switch menu or trust prompt) before a follow-up turn; the human cancels/exits the app (or the app crashes) → `maestro_exited` is written to `signal`, but `_wait_for_input` keeps looping for 30 minutes and eventually fails with `timeout` instead of `aborted`.
- **Evidence:** `verified` — reproduced in a private tmux session with `_launch_cmd` printing a Codex menu footer (`enter select · esc back`) and exiting: `app_already_exited: true`, `modal_still_true_after_exit: true`, `_wait_for_input` returned `False` after hanging for the full timeout (`2.21s` on a `2.0s` timeout).
- **Suggested fix:** Pass `signal` and `state["launch"]` into `_wait_for_input` and abort immediately when `maestro_exited == launch` appears in `_signal_lines(signal)` (or when `pane_current_command` is no longer the app).

### F-07 — `high`
- **Where:** `maestro/src/maestro/reviews.py:1532-1551`, `maestro/src/maestro/drive.py:72-95,197-201`
- **What is wrong:** `lead_slot_status` computes the required lead slot as `1 + len({j["round"] for j in done_review_jobs if findings})`, never accounting for failed validations (`checks_not_passed`). When a lead's first commit fails the registered checks (`validating -> implementing`), `drive` stops with `review_not_started` (`checks_not_passed`), and every subsequent `flow drive` sees `lead_slot_status == "done"` for slot 1, skips calling the lead, and re-runs the failing check on the same broken commit indefinitely.
- **Failure scenario:** Round 1 lead writes code that fails `[checks.unit]`, `reviews.commit_exact` commits it (`lead_committed` for slot 1), `request_review` fails validation and transitions `validating -> implementing`, `drive` stops → running `flow drive <run_id>` again never invokes the lead to fix the failing test (`lead_invocations_after_2_drives == 1`) and stops with `checks_not_passed` again.
- **Evidence:** `verified` — reproduced with `drive.drive` on a temp repo where `claude_lead#1` wrote buggy code failing `unittest`, then updating `claude_lead#2` to fix it and calling `drive.drive` a second time: `drive1` and `drive2` both returned `{"stopped": "review_not_started", "state": "implementing", "reason": "checks_not_passed"}` with `lead_invocations_after_2_drives: 1`.
- **Suggested fix:** Either include failed validations of the latest committed candidate in the slot formula (passing the failed check logs into `prompts.lead` for the next lead call) or explicitly park in `needs_decision` with a `next_command` that lets the human fix or authorize a validation-fix lead call.

### F-08 — `high`
- **Where:** `maestro/src/maestro/reviews.py:1639-1657`
- **What is wrong:** `lead_implement` determines whether the lead changed anything solely from `check["uncommitted"]` (`approved = sorted({c["path"] for c in check["uncommitted"]})`), ignoring `check["changes"]` (committed changes in `base_sha..HEAD`). If a lead (e.g., Codex under `-s workspace-write`, or an interactive lead) runs `git commit` on its own valid in-scope edits, `lead_implement` falsely records `lead_no_changes` and parks the run in `needs_decision`.
- **Failure scenario:** An interactive or Codex lead edits `src/app.py` (in scope) and commits it inside its worktree → `check["uncommitted"]` is `[]`, so `lead_implement` records `lead_no_changes`, transitions `implementing -> needs_decision`, and refuses to proceed to review even though `HEAD` advanced with valid in-scope changes.
- **Evidence:** `verified` — reproduced via `drive.drive` with an in-scope commit made inside the worktree during `_invoke`: returned `state: "needs_decision"`, `decision_reason: "lead_no_changes"`, `outcome.stopped: "lead_no_changes"`.
- **Suggested fix:** Capture `pre_head = git(wt, "rev-parse", "HEAD")` before calling the adapter; if `approved` is empty and `post_head != pre_head` with `check["ok"]`, either record `lead_committed` for `post_head` (after verifying no out-of-scope commits) or squash/re-commit under the runtime identity instead of reporting `lead_no_changes`.

### F-09 — `medium`
- **Where:** `maestro/src/maestro/reviews.py:1354-1371`, `maestro/src/maestro/adapters/interactive.py:296-306`
- **What is wrong:** `reviews._settle_attempts` requires every unfinished real attempt (`invocations.ok IS NULL`) to have a `PGID_FILE` (`pgid`) before `resume --restart` can run, failing with `attempt_state_unknown` for `LAUNCH_GRACE_S` (120 seconds) when absent. Interactive review calls do not use `base.run_cli` and never write `PGID_FILE`, so killing a detached interactive review worker makes `resume --restart` fail for 2 minutes and afterwards fails to terminate the orphaned interactive app before sweeping packets.
- **Failure scenario:** A detached `_run-job` worker running an interactive Codex/Claude review is killed (`SIGKILL`) or crashes; `reconcile` marks the job `interrupted`; the user runs `./dev/flow resume <run_id> --restart` → fails with `attempt_state_unknown` (`retry in 120s`), and after 120s `kill_attempt_groups` kills nothing while `_sweep_packets` deletes the packet directory out from under the still-running app.
- **Evidence:** `verified` — simulated an interrupted interactive review job with an in-flight `invocations` row and called `reviews.resume(..., restart=True)`: raised `MaestroError` `('attempt_state_unknown', 'attempt A-dead12345678 of j-... may still be starting (no process group record yet); retry in 120s')`.
- **Suggested fix:** Have `interactive.py` record the launched tmux pane/process metadata in `PGID_FILE` (or settle interactive attempts via `studio/<provider>.json` + `tmux list-panes #{pane_pid}`) and kill the pane's process group during `_settle_attempts`.

### F-10 — `medium`
- **Where:** `maestro/src/maestro/adapters/interactive.py:90-110,336-343`
- **What is wrong:** `limit_line` and `modal` scan plain `tmux capture-pane -p` text using unanchored case-insensitive substring matches (`"hit your usage limit"` in the last 15 non-empty lines; `"enter to confirm"`, `"esc to cancel"`, etc. in the last 8 non-empty lines). Any repository code, diff, test fixture, or model explanation displayed in the pane that mentions those substrings triggers a false positive, immediately aborting a healthy turn (`limit_line`) or blocking follow-ups until timeout (`modal`).
- **Failure scenario:** Using interactive Maestro on a codebase that contains usage-limit or TUI-handling code (including Maestro's own `interactive.py` or `test_interactive.py`) displays `LIMIT_MARKS = ("hit your usage limit",)` or `"enter to confirm"` in the pane → within 5s `limit_line` matches it, marks the healthy turn `aborted`, clears `studio/<provider>.json`, and leaves the app still editing the worktree; or `_wait_for_input` stalls until `interactive_timeout_seconds`.
- **Evidence:** `verified` — `interactive.limit_line('⏺ Reading src/maestro/adapters/interactive.py\n  LIMIT_MARKS = ("hit your usage limit",)\n  Working on the fix...\n')` returned `'LIMIT_MARKS = ("hit your usage limit",)'`, and `interactive.modal("  # checks 'enter to confirm' in footer\n")` returned `True`.
- **Suggested fix:** Anchor `modal` and `limit_line` to the observed CLI chrome/box/prefix patterns (e.g., Codex's `■ You’ve hit your usage limit` / footer line structure) and check whether the pane output has actually stopped changing before declaring a usage-limit abort.

### F-11 — `medium`
- **Where:** `maestro/src/maestro/reviews.py:117-122,1630-1635`, `maestro/src/maestro/adapters/base.py:41`, `maestro/src/maestro/adapters/interactive.py:367-397`, `maestro/src/maestro/drive.py:58`
- **What is wrong:** Several cap and timeout controls disagree with config or ADR-0002:
  1. Despite `ADR-0002` rule 2(c) ("enforce budgets from its own accounting") and `base.py:41` ("runtime still enforces its own"), no code in the runtime tracks or enforces a cumulative USD cap across calls (`cost_usd` is only summed for display in `metrics.py`/`demo.py`).
  2. `reviews._budget` does not validate `[review] max_usd` (negative, zero, non-finite, or non-numeric values are accepted and later misbehave in `claude.py:38`).
  3. On `error_max_budget_usd` (`res.ok == False`), `lead_implement:1630-1635` raises `implement_failed` without checking whether Claude already left edits in the worktree (`ADR-0002` rule 2(b)).
  4. `interactive.review` runs up to 2 real model turns (initial + JSON retry) under a single `max_real_calls` slot and gives *each* turn plus the pane lock wait a fresh `timeout` (up to `3 × interactive_timeout_seconds`), while `drive._wait_round:58` computes its deadline from `[review] timeout_seconds` rather than `[review] interactive_timeout_seconds`.
- **Failure scenario:** Configuring `[review] timeout_seconds = 300` and `[review] interactive_timeout_seconds = 1800` causes `drive._wait_round` to fail with `drive_timeout` at 660s while an interactive review is legitimately running. Setting `[review] max_usd = -5.0` is accepted by `_budget`.
- **Evidence:** `verified` (`reviews._budget` accepted `max_usd = -5.0`; grep over `src/maestro/` confirmed `cost_usd` is never compared against any cap) and `reasoned` (for `drive.py:58` and `interactive.py:367-397` timeout math).
- **Suggested fix:** Validate `max_usd` as a positive finite float in `reviews._budget`, add optional cumulative `[review] max_run_usd` enforcement in `_start_invocation`, run `scope_check` (and report dirty files) when a lead call fails, pass a shared `deadline` across `_review_turns`, and have `drive._wait_round` use `max(timeout_seconds, interactive_timeout_seconds)` for interactive jobs.

### F-12 — `medium`
- **Where:** `maestro/tests/test_p9_template.py:146-156`, `maestro/pyproject.toml:29-30`, `maestro/docs/TEST_RESULTS.md:78-96`
- **What is wrong:** `deps_dir` in `tests/test_p9_template.py:150` unconditionally calls `metadata.distribution("slack_sdk")`, causing 17 bootstrap/template tests across `test_p9_template.py`, `test_p9_review_fixes_install.py`, and `test_p9_final_fixes_install.py` to error at fixture setup whenever the optional `[slack]` extra is not installed (including the exact install command in `README.md` and this review's setup). Additionally, `pyproject.toml` sets `testpaths = ["tests"]`, so running `pytest -q` silently omits all 174 tests under `packages/` (`memory-interface` and `semantic-memory`), even though `TEST_RESULTS.md` calls the 753-test run "full suite" (down from 912 in v0.3.1).
- **Failure scenario:** A developer or CI follows `README.md` (`pip install -e . -e packages/memory-interface -e packages/semantic-memory` + `pytest -q`) → 17 tests crash with `PackageNotFoundError: No package metadata was found for slack_sdk`, and the 174 memory package tests never execute.
- **Evidence:** `verified` — running `.venv/bin/python -m pytest -q` after the exact setup install produced `704 passed, 2 skipped, 17 errors` (all 17 errors at `tests/test_p9_template.py:150` on `slack_sdk`), and `.venv/bin/python -m pytest packages -q` ran `174 passed` additional tests.
- **Suggested fix:** Make `slack_sdk` optional in `deps_dir` (skipping only `test_pin_extras_install_the_optional_dependencies` when `slack_sdk` is absent), and add `"packages"` to `[tool.pytest.ini_options] testpaths` in `pyproject.toml`.

### F-13 — `medium`
- **Where:** `maestro/src/maestro/reviews.py:1165-1199`
- **What is wrong:** `reviews._evaluate` triggers `rework_required` (or `review_budget_exhausted`) whenever `statuses` is non-empty—i.e., whenever *any* finding exists regardless of severity, because `respond` requires a response for every finding. Consequently, even a single `minor` nit forces a full rework round (and `drive` answers it `"fixed"`), while the `blocking = [... if f["severity"] == "blocking"]` check on line 1190 is unreachable dead code inside the `else:` branch (where `statuses` is already empty).
- **Failure scenario:** A reviewer approves the implementation functionally but adds one `severity: "minor"` style comment in a run with `max_review_rounds: 1` → `drive` responds `"fixed"`, `_evaluate` hits `elif statuses:` and parks the run in `needs_decision` (`review_budget_exhausted`) instead of completing.
- **Evidence:** `verified` — reproduced with a single `severity: "minor"` finding and `max_review_rounds: 1`: `drive.drive` stopped in `state: "needs_decision"`, `decision_reason: "review_budget_exhausted"`.
- **Suggested fix:** Decide whether `minor`/`major` findings should trigger rework; if only `blocking` (or `fixed`/`disputed` on blocking) findings require rework, filter `statuses` accordingly so the `blocking` check is meaningful, or document explicitly that every finding of any severity blocks completion.

### F-14 — `medium`
- **Where:** `maestro/src/maestro/cli.py:281-306`, `maestro/src/maestro/context_routing.py:80-95`
- **What is wrong:** `cli.context_cmd` (`flow context request`) calls `reviews._memory(...)` *before* `context_routing.handle` validates the request, and passes the generic `requester_role` (`"lead"` / `"reviewer"`) to `memory_bridge.issue_grant` instead of the configured role name (`claude_lead`, `codex_reviewer`). In addition, `context_routing.handle` hashes only `req` to form `request_id` and writes `{request, decision}` with `write_once`, so retrying a previously rejected request after the condition clears fails with `artifact_conflict`.
- **Failure scenario:** (1) A blind `initial` reviewer submits a `context request` for `L2`; `cli.context_cmd` executes `reviews._memory` and issues a memory grant before `context_routing.validate` rejects it as `blind_phase_widening`. (2) A lead role with custom scopes in `memory-policy.yaml` (`claude_lead: [project, research]`) calls `context request` with `requester_role: "lead"` and receives only `default` scopes.
- **Evidence:** `reasoned` — read `cli.py:296-306`, `memory_bridge.py:183`, and `context_routing.py:80-95` end-to-end.
- **Suggested fix:** Validate the context request in `context_routing.validate` before calling `reviews._memory`, map `"lead"`/`"reviewer"` to the concrete `<provider>_lead`/`<provider>_reviewer` role from the frozen plan when issuing grants, and include the decision/timestamp (or a nonce) when naming rejected context-request records.

### F-15 — `medium`
- **Where:** `maestro/pyproject.toml:12`, `maestro/src/maestro/memory_bridge.py:47-48`, `maestro/docs/ARCHITECTURE.md:18`, `maestro/docs/decisions/ADR-0001-repository-and-scope.md:20`
- **What is wrong:** `ARCHITECTURE.md` and `ADR-0001 C10` state that `maestro-runtime` depends only on `memory-interface`, loads providers by name from config, and never imports `semantic-memory` directly. In reality, `pyproject.toml:12` declares `"maestro-semantic-memory"` as a required runtime dependency and `memory_bridge.py:47-48` imports `FileMemoryProvider`, `GitSourceError`, `catalog_from_docs`, and `read_verified` unconditionally at module import time.
- **Failure scenario:** Installing `maestro-runtime` with `memory-interface` and a third-party `MemoryProvider` (without `maestro-semantic-memory`) fails at package resolution and at `import maestro.memory_bridge` (`ModuleNotFoundError`).
- **Evidence:** `verified` — direct inspection of `pyproject.toml:12` and `memory_bridge.py:47-48`.
- **Suggested fix:** Load `FileMemoryProvider` via Python entry points (matching ADR-0001 C10) and move `read_verified`/`catalog_from_docs` helpers either into `memory-interface` or behind the provider plugin, or amend `ADR-0001 C10` and `ARCHITECTURE.md` to reflect the hard dependency.

### F-16 — `medium`
- **Where:** `maestro/tests/fixtures/stub_cli/demo_stub.py:53-135`, `maestro/tests/test_interactive.py:29-50`
- **What is wrong:** `demo_stub.py` diverges from the recorded real CLI behaviors in ways that allow broken runtime code to pass stub tests:
  1. In `tui()` (line 66), the stub `claude` reads any file path directly and ignores `--add-dir`, masking F-05's Round-2 `--add-dir` mismatch.
  2. In headless mode (lines 101-108), stub `claude` emits a single JSON line instead of multi-line `stream-json` events (`system/init`, `assistant`, `user`, `result`, per `ADR-0013`), so `demo --real` stub tests never exercise multi-line stream parsing.
  3. In `tui()` (line 80), stub `codex` parses `notify=` with `json.loads` instead of TOML and ignores `-s`/`-a`/`-C`, and stub `agy` (lines 122-160) never validates `-p=`, `--mode plan`, `--sandbox`, `--print-timeout`, or `--settings` and does not load `AGENTS.md`/`GEMINI.md` from cwd (`ADR-0002` rule 5/6).
- **Failure scenario:** A regression in `--add-dir` (F-05), `stream-json` multi-event framing, TOML quoting in Codex `-c notify=...`, or `agy` CLI flags passes the entire stub test suite (`test_demo.py`, `test_interactive.py`, `test_p8_specialists.py`) and only breaks against real CLIs.
- **Evidence:** `reasoned` — direct comparison of `demo_stub.py:53-160` against `ADR-0002`, `ADR-0008`, `ADR-0013`, and `ADR-0014`.
- **Suggested fix:** Make `demo_stub.py` enforce `--add-dir` / cwd read boundaries for interactive Claude, emit multi-line `stream-json` events for headless Claude, parse Codex `-c notify=...` with `tomllib`, and validate `agy`'s required read-only flags.

### F-17 — `medium`
- **Where:** `maestro/src/maestro/install.py:124-181`, `maestro-template/dev/bootstrap.py:216-254`, `maestro-template/orchestration/models.yaml:47`, `maestro-template/.gitignore:1-2`, `maestro/docs/IMPLEMENTATION_PLAN.md:190`
- **What is wrong:** Template and runtime disagree on three configuration/policy items:
  1. `maestro-template/dev/bootstrap.py` reads and validates `[runtime] extras` (e.g., `["slack"]`), but `maestro/src/maestro/install.py:check_pin` never checks `[runtime] extras`, so `./dev/flow doctor` reports `runtime_pin.status == "ok"` even when declared extras are not installed.
  2. `maestro-template/orchestration/models.yaml:47` (and `demo.json`) sets `policy.allow_unverified_effort: false`, a key the runtime never reads or validates anywhere.
  3. `maestro-template/.gitignore` only ignores `.maestro/` and `__pycache__/`, omitting the two private spec paths that `IMPLEMENTATION_PLAN.md` §7 explicitly required in *both* repos' `.gitignore`.
- **Failure scenario:** A user adds `extras = ["slack"]` to `orchestration/config.toml` without re-running `./dev/bootstrap` → `./dev/flow doctor` falsely reports `runtime_pin.status: "ok"` instead of flagging the missing extra and recommending `./dev/bootstrap`.
- **Evidence:** `verified` — inspected `install.py:124-181`, `bootstrap.py:216-254`, `maestro-template/.gitignore`, and grepped `allow_unverified_effort` across `src/maestro/` (zero references).
- **Suggested fix:** Have `install.check_pin` validate `[runtime] extras` and check that each extra's dependencies are installed, either enforce or remove `allow_unverified_effort` from `models.yaml`, and add the two spec paths (or document their omission) in `maestro-template/.gitignore`.

### F-18 — `low`
- **Where:** `maestro/docs/CURRENT_STATE.md:14,22,24`, `maestro/docs/TEST_RESULTS.md:72,78-96`, `maestro/src/maestro/doctor.py:25-49`, `maestro/docs/ARCHITECTURE.md:1`, `maestro/docs/PROJECT_OVERVIEW.md:12,15`, `maestro/docs/handoffs/bootstrap.md:22-24`, `maestro-template/README.md:130`
- **What is wrong:** Multiple status, count, and capability labels are stale or self-contradictory at tag `v0.4.2`:
  - `CURRENT_STATE.md` lists `Release: v0.4.1` (omitting `v0.4.2`), omits `HierarchicalMemoryProvider` from `Code:`, and still lists `"a real mode C run"` under `Still unverified` even though `P9`, `MVP_ACCEPTANCE.md`, and `TEST_RESULTS.md` record two real mode C runs.
  - `TEST_RESULTS.md:72` reports the cumulative real-call total through 2026-12-18 as `139` by counting `"P1–P5 20"`, but `IMPLEMENTATION_PLAN.md` §7.1 recorded `31` real calls in P1–P4 (27 P1 + 4 reviews) and `TEST_RESULTS.md:34` recorded `20` in P5 alone (totaling `51`, not `20` — understating cumulative calls by 31). Lines 78–96 also label the 747/750/753-test runs `"full suite"` while excluding 174 memory-package tests.
  - `doctor.py:CAPABILITIES` still marks reviewer OS isolation, Neon/Carbon/Hydrogen specialists, and Slack as `"unverified"` (contradicting `MVP_ACCEPTANCE.md` and `TEST_RESULTS.md`), while marking interactive controllers `"enforced"` despite the interactive fix loop being unverified.
  - `docs/ARCHITECTURE.md` still has title `(target; nothing implemented yet)`, `AGENTS.md:6` calls `src/maestro/` `planned`, `docs/PROJECT_OVERVIEW.md:12` still claims Neon turns requests into specs/plans (which `CHANGELOG.md` 0.4.0 explicitly removed from `README.md`), `docs/handoffs/bootstrap.md:22` still says `Branch test/interactive-parallel (not pushed)`, and `maestro-template/README.md:130` + `ci.yml:2` still say `.github/workflows/ci.yml` is `unverified until this repository is pushed` despite `v0.4.2` being pushed.
- **Failure scenario:** Operators or agents running `./dev/flow doctor` or reading `CURRENT_STATE.md`/`TEST_RESULTS.md` receive conflicting verification labels and wrong call counts.
- **Evidence:** `verified` — direct inspection and arithmetic cross-check of the cited lines. (Note: `TEST_RESULTS.md` and `handoffs/bootstrap.md` do honestly label the real interactive fix loop as inconclusive/unverified, and neither `README.md` nor `CHANGELOG.md` claims otherwise.)
- **Suggested fix:** Add a release-checklist verification step that updates `CURRENT_STATE.md`, `doctor.py:CAPABILITIES`, `TEST_RESULTS.md` totals, and `handoffs/bootstrap.md` before tagging, and reconcile `ARCHITECTURE.md`/`PROJECT_OVERVIEW.md`.

### F-19 — `low`
- **Where:** `maestro/src/maestro/slack_bridge.py:55,332-336`
- **What is wrong:** In `Bridge._handle`, the substring check `any(s in text.lower() for s in STATUS_QUERIES)` (`"보고"`, `"status"`, `"어디까지"`) runs *before* checking `msg.get("thread_ts")`. Any follow-up question or reply inside an open question's Slack thread that happens to contain the word `"status"` (or `"보고"`) is hijacked as a global run-status query instead of reaching the question's clarify/confirm/answer handler.
- **Failure scenario:** The approver replies `"Why does status matter here?"` inside `Q-1`'s DM thread → instead of returning `clarify` for `Q-1`, Slack posts a top-level status summary of all runs (`outcome: "status"`).
- **Evidence:** `verified` — reproduced via `Bridge.receive` + `Bridge.process` with a threaded message `"Why does status matter here?"`: returned `{"outcome": "status"}` instead of `{"outcome": "clarify", "question_id": "Q-1"}`.
- **Suggested fix:** Check `thread_ts` (and `posted = self._posted(...)`) before matching `STATUS_QUERIES`, or only match `STATUS_QUERIES` on non-threaded DM messages / exact matches.

### F-20 — `low`
- **Where:** `maestro/src/maestro/spec.py:162-163,219-222`, `maestro/src/maestro/reviews.py:350-352,892-896`
- **What is wrong:** `spec.validate_plan` still hard-rejects any non-empty `plan["specialist_jobs"]` (`"specialist_jobs are not supported yet; use []"`) even though P8 implemented specialist jobs (`specialists.py` only supports ad-hoc `flow specialists --submit`, not plan-declared jobs). Also, `validate_plan` checks `max_review_calls >= max_review_rounds * (2 if parallel else 1)`, ignoring multi-slot or multi-phase plans where `calls_per_round(plan)` is larger; such plans pass `submit` and then immediately park in `needs_decision` (`review_budget_exhausted`) on Round 1.
- **Failure scenario:** Submitting a plan with a 2-phase blind slot + 1 independent slot (3 calls/round) and `max_review_rounds: 1, max_review_calls: 2` succeeds at `submit`, runs the lead call, and immediately parks at `review_budget_exhausted` before starting Round 1 review.
- **Evidence:** `reasoned` — read `spec.py:162-163,219-222` and `reviews.py:350-352,892-896` (`test_p7_review_routing.py:210` exercises this at review time rather than submit time).
- **Suggested fix:** Use `calls_per_round(plan)` in `spec.validate_plan` so under-budgeted multi-slot/multi-phase plans fail fast at `submit`, and either wire `plan.specialist_jobs` or document in `ADR-0009` that specialist jobs are intentionally CLI-submitted only.

### F-21 — `low`
- **Where:** `maestro/src/maestro/terminal.py:153-163,225`, `maestro/src/maestro/adapters/interactive.py:140-143,298,334,342`, `maestro/src/maestro/reviews.py:525-530`
- **What is wrong:** `studio.json` and `.maestro/studio/<provider>.json` are written non-atomically with `Path.write_text(...)` and read outside `studio.lock`, risking torn reads under concurrent workers (where `_load` returns `{}` and falls back to `socket=None`, opening a second studio on the default tmux server). In addition, when an interactive review times out or aborts on a usage limit, `interactive.py` intentionally leaves the app open in its pane, yet `reviews._run_claimed`'s `finally:` block immediately `shutil.rmtree`s `packet_dir` out from under the open app.
- **Failure scenario:** Two parallel mode-C interactive workers open/update `studio.json` concurrently and one reads partial JSON, losing the custom `socket` name. Or an interactive review times out so the human inspects the open pane, but its cwd (`packet_dir`) has already been deleted.
- **Evidence:** `reasoned` — read `terminal.py:153-225`, `interactive.py:140-143,298`, and `reviews.py:525-530`.
- **Suggested fix:** Write `studio.json` and `studio/<provider>.json` with `artifacts.replace_file` and read `studio.json` inside `studio.lock`; document or defer `packet_dir` cleanup when an interactive review is left open for inspection.

### F-22 — `low`
- **Where:** `maestro/src/maestro/cli.py:381`, `maestro/src/maestro/terminal.py:182-184`
- **What is wrong:** `maestro reviews <run_id>` hardcodes `"cost": "unmeasured"` for every job instead of reading reported `cost_usd` from `invocations`. Also, `start --studio --drive <run_id>` unconditionally runs `tmux send-keys` into the `console` pane without checking whether a prior `drive` or another command is already running in that pane.
- **Failure scenario:** Running `./dev/start --studio --drive r-2` while `r-1` is still running in the console pane types `./dev/flow drive r-2` into `r-1`'s stdin instead of starting `r-2` (or reporting busy).
- **Evidence:** `reasoned` — read `cli.py:381` and `terminal.py:182-184`.
- **Suggested fix:** Compute per-job cost from `invocations` in `reviews_cmd` (returning `"unmeasured"` only when no invocation reported cost), and check `pane_current_command` (or reject if non-shell) before typing into the console pane in `terminal.studio`.

---

## Design Risks

1. **Interactive controller fragility (`interactive.py`):** Driving TUIs via `tmux capture-pane` text scraping (`MODAL_MARKS`, `LIMIT_MARKS`, trust strings) and `send-keys` couples correctness to undocumented UI copy of rapidly updating CLIs (`claude` updated 2.1.348→2.1.352 and `agy` 1.5.31→1.6.0 within 3 days). Any wording change silently causes 30-minute hangs or premature aborts (F-05, F-06, F-10), while losing headless isolation and cost caps (F-01, F-04, F-11).
2. **Complexity not paying for itself:**
   - The entire L1/L2 lead packet & memory retrieval pipeline (`memory_bridge`, `FileMemoryProvider`, `HierarchicalMemoryProvider`, `packets`, `context_routing`) currently has zero effect on lead execution because `prompts.lead` ignores everything except `request.md` and `requirements.json` (F-02).
   - Multi-phase blind review (`initial` → `reveal` → `reconciliation`) adds substantial scheduling, sealing, and verdict-validation machinery, yet verdicts never affect completion or rework (F-03).
   - `HierarchicalMemoryProvider` (`tree`, ~480 LOC + benchmark harness) performs strictly worse than `FileMemoryProvider` in latency and recall on the project's own benchmark (`docs/benchmarks/p10/README.md`) and rebuilds the canonical tree `O(sources)` per request.
3. **Single points of failure:**
   - `.maestro/state.sqlite3` has no schema migrations (`SCHEMA_VERSION = 3` rejects older DBs), making in-flight runs across runtime upgrades unrecoverable.
   - macOS-only `/usr/bin/sandbox-exec` (deprecated by Apple) with `(allow default)` is the sole OS boundary for reviewers; Codex's inability to nest Seatbelt forces `-s danger-full-access`, weakening isolation whenever OS isolation is turned on (F-01, F-04).

---

## Plan Coverage Table

| Phase / Acceptance Item | Status | Evidence |
|---|---|---|
| **P0** Repo init, `.gitignore` for specs, dev docs, ADR-0001 | **partial** | `maestro` repo complies (`git ls-files` clean); `maestro-template/.gitignore` omits the two private spec paths required by `IMPLEMENTATION_PLAN.md` §7 (F-17); `ARCHITECTURE.md` / `AGENTS.md` still carry pre-implementation headers (F-18). |
| **P1** CLI probes & Step 1 manual baseline (ADR-0002) | **implemented** (with stale claims) | Probes in `scripts/step0/`, matrix in `ADR-0002`. However, ADR-0002 rule 2(b)–(c) (check diff on `is_error`, enforce cumulative budget from runtime accounting) is not implemented (F-11), and P1 Codex network denial was negated by P7's `-s danger-full-access` swap (F-04). |
| **P2** Core runtime, state machine, brief v2 / plan v3, `memory-interface` | **implemented** | `runs.py`, `store.py`, `spec.py`, `model_registry.py`, `packages/memory-interface/` implemented and tested (174 package tests pass when invoked explicitly). `context request` has ordering/role bugs (F-14). |
| **P3** `FileMemoryProvider` (M1, Korean FTS5, ADR-0004) | **implemented** | `packages/semantic-memory/file_provider.py` passes contract & Korean FTS5 tests (`pytest packages -q`: 174 passed). Runtime violates C10 boundary by directly importing `semantic_memory` (F-15), and retrieved memory never reaches leads (F-02). |
| **P4** Orchestration, packets, worktrees, A/B review loop, adapters | **partial** | Worktrees, scope checks, candidate freezing, detached workers, and A/B review loop work; however L1/L2 lead packet contents are dropped in `prompts.lead` (F-02), `lead_implement` breaks on self-committing leads (F-08), and `minor` findings force rework (F-13). |
| **P5** Real adapters (`effort_map`), `doctor`, `demo --real` A & B | **implemented** (mislabelled in `doctor.py`) | `effort_map` and real A/B demos implemented; `doctor.py:CAPABILITIES` is stale (F-18) and `_budget` fails to validate `max_usd` (F-11). |
| **P6** HITL: question box, Slack (fake + real in v0.2.0), reporting, `watch`, `cancel`, `start` | **implemented** | Question box, shared `apply_answer`, resume keys, Slack Socket Mode + outbox reconciliation, reporting, `watch`, `cancel`, `start` implemented and tested. Minor Slack thread-reply hijack on `"status"` (F-19); iTerm2 `-CC` GUI and Slack disconnect/redelivery remain unverified. |
| **P7** Mode C parallel, delegations, risk-based review, two-pass blind, OS isolation | **partial** | Mode C worktrees, `ready`, integration verification, delegations, and `review-policy.yaml` work; however two-pass blind `verdicts` (`retracted`) are ignored by completion/rework/re-prompting (F-03), and OS isolation for Codex runs `-s danger-full-access` without network or home-read denial (F-04). |
| **P8** Gemini roles (Neon, Carbon, Hydrogen via `agy`), document gate | **implemented** (partial plan wiring) | `specialists.py`, placeholder draft checking, claims verification, fallback approval, and 2-adapter document gate are implemented. `plan.specialist_jobs` is still hard-rejected in `spec.py` (F-20), and `doctor.py` still labels specialists `unverified` (F-18). |
| **P9** `maestro-template`, `dev/bootstrap`, `flow drive`, `metrics.json` | **partial** | Template pin (`a1b44814...`, `0.4.2`) matches `maestro` v0.4.2; `bootstrap.py` atomic switch and `metrics.json` work. `drive` gets stuck after `checks_not_passed` (F-07), `install.check_pin` ignores `[runtime] extras` (F-17), and 17 template tests error without optional `slack_sdk` (F-12). |
| **P10** Hierarchical Memory (M2) & M5 benchmark (ADR-0012) | **implemented** (opt-in, did not beat File) | `HierarchicalMemoryProvider` passes contract suite; M5 benchmark honestly reports File stays default. Package tests are omitted from default `pytest -q` (F-12). |
| **v0.3.x** Live panes (`maestro tail`, per-run tmux windows, ADR-0013) | **implemented** | `live.py`, Claude `stream-json --verbose`, per-run tmux windows implemented and tested. |
| **v0.4.0–v0.4.2** Studio & interactive controller (ADR-0014 + amendments) | **partial** (unverified fix loop, security/hang bugs) | Studio creation and single-round interactive demo work; however interactive Codex reviewer can write `~/.codex` and forge `attempt/stdout` (F-01), Claude Round-2 has `--add-dir` and stale `Stop`-offset bugs (F-05), `_wait_for_input` hangs on menu exit (F-06), `resume --restart` breaks on interactive workers (F-09), screen checks false-match code (F-10), and `drive._wait_round` uses the wrong timeout (F-11). |
| **MVP Acceptance: A/B real** | **real** | Consistent with `TEST_RESULTS.md`. |
| **MVP Acceptance: Mode C real** | **real** (contradicted by `CURRENT_STATE.md`) | `MVP_ACCEPTANCE.md` and `TEST_RESULTS.md` record real mode C; `CURRENT_STATE.md:24` still lists `"a real mode C run"` under `Still unverified` (F-18). |
| **MVP Acceptance: Specialists & doc gate** | **real gate / unverified quality** | Honestly labelled in `MVP_ACCEPTANCE.md`; stale in `doctor.py:41` (F-18). |
| **MVP Acceptance: Slack decision & resume** | **real** (disconnect/redelivery fake) | Honestly labelled in `MVP_ACCEPTANCE.md`; stale in `doctor.py:47` (F-18). |
| **MVP Acceptance: Long-term context restore / FileMemoryProvider** | **mislabelled / partial** | `MVP_ACCEPTANCE.md` lists both as `fake` (tested in isolation), which obscures that `prompts.lead` drops all L1/L2 decisions, handoffs, contracts, and memory items during actual runs (F-02). |

---

## Test Run

### 1. Exact command from setup instructions (default `testpaths = ["tests"]`, without optional `slack_sdk`)
```bash
cd /tmp/maestro-review.sXRdy3/maestro
python3 -m venv .venv
.venv/bin/pip install -e . -e packages/memory-interface -e packages/semantic-memory pytest
.venv/bin/python -m pytest -q
```
- **Result:** `704 passed, 2 skipped, 17 errors in 225.89s (0:03:45)` (exit code `1`)
- **Skipped (2):** `tests/test_slack_live.py` (opt-in `MAESTRO_REAL_SLACK=1`) and `tests/test_slack_real_transport.py` (`pytest.importorskip("slack_sdk")`).
- **Errors (17):** All 17 failed at fixture setup in `tests/test_p9_template.py:150` (`deps_dir`):
  ```text
  tests/test_p9_template.py:150: in deps_dir
      for name in ("PyYAML", "fastjsonschema", "slack_sdk"):  # slack_sdk: the [slack] extra
          dist = metadata.distribution(name)
  E   importlib.metadata.PackageNotFoundError: No package metadata was found for slack_sdk
  ```
  Affected tests: 4 in `tests/test_p9_final_fixes_install.py`, 10 in `tests/test_p9_review_fixes_install.py`, and 3 in `tests/test_p9_template.py`.

### 2. Memory package tests (omitted by `pytest -q` due to `pyproject.toml` `testpaths = ["tests"]`)
```bash
cd /tmp/maestro-review.sXRdy3/maestro && .venv/bin/python -m pytest packages -q
```
- **Result:** `174 passed in 67.12s (0:01:07)` (exit code `0`)

---

## Unverified

- **Real CLI behavior (`claude`, `codex`, `agy`):** Per review rules, no real CLI was invoked. In particular, whether real interactive `claude` prompts or refuses when asked to read `attempt_2/prompt.txt` outside `--add-dir attempt_1` (F-05 part 1), real interactive multi-round fix-loop behavior, Claude's exact usage-limit pane text, `codex -c notify=<json>` TOML edge cases with non-ASCII/special paths, and `agy` interactive conductor behavior could not be tested live.
- **Real Slack transport and live round trip:** `slack_sdk` was not installed (outside the prompt's install command) and no live Slack workspace was contacted; `tests/test_slack_real_transport.py` and `tests/test_slack_live.py` were skipped.
- **GitHub network install / CI workflow:** `./dev/bootstrap` against GitHub and `maestro-template/.github/workflows/ci.yml` were inspected only by reading, per review rules.
- **iTerm2 `-CC` GUI mode:** Not testable in a headless review environment.
