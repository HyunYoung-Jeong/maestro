# ADR-0006 — P5 real-adapter settings and the five combination probes

- Date: 2026-12-16 · Status: accepted for P5 · Evidence: `scripts/step0/probe_p5.py`, raw results in the git-ignored `.maestro/step0/p5/` (7 real calls, canary fixture only).

## Probe results (all **real**)
| ADR-0005 A4 item | Result | Consequence |
|---|---|---|
| Claude lead with `--safe-mode --strict-mcp-config --permission-mode acceptEdits` | ✅ edits and new files work; the project CLAUDE.md canary was not seen | use it for the Claude lead |
| Claude lead running tests with Bash | ❌ under `acceptEdits`, Bash calls are permission-denied in `-p` mode (`permission_denials`) | the lead tool set stays `Read,Edit,Write,Glob,Grep`; the runtime runs the registered checks on the frozen candidate (ADR-0005 R1′). No unverified allow-list flag is used |
| Codex `exec resume` sandbox | ❌ a thread started with `-s workspace-write` (or `read-only`) runs read-only after `exec resume`, and writes are rejected as approval requests. The CLI suggests `--config approval_policy=...`; that is unverified and not used | the Codex lead does **not** resume: each round is a fresh `exec -s workspace-write` with the packet and the previous findings (headless controller, spec §4.4). Codex resume stays usable only for read-only follow-ups |
| agy `--mode plan --sandbox --settings <deny>` + `--json-schema` | ✅ `structured_output` returned | usable for P8 read-only roles |
| Codex prompt starting with `-`, passed with one leading space | ✅ correct structured result | keep `base.safe_positional` |

Also observed: Codex `exec` loads the project's AGENTS.md (the fixture canary appeared). That is expected for a lead working in its worktree; reviewers keep running in a materialized packet dir. `-o <file>` worked in the real P3/P4 review runs, so it is now **verified** for `codex exec`.

## effort_map (ADR-0001 C8) — values used for real runs
Only values already exercised in P1/P5:
- Claude: model alias `sonnet`, effort via `--effort low` → `effort_map: {low: {flags: ["--effort", "low"]}}`.
- Codex: `gpt-6.3-astra`, effort via `-c model_reasoning_effort=low` → `effort_map: {low: {flags: ["-c", "model_reasoning_effort=low"]}}`.
- agy: the effort is the model-ID suffix → `effort_map: {low: {model_id: "gemini-4-hydrogen-low"}}` (P8).
Other efforts stay unconfigured until measured. These live in config (`models.yaml`), never in code.

## Runtime choices added in the P5 build
- `real_status` per role (`configured | unsupported | unconfigured: <reason>`); a role that isn't `configured` is refused before any state change or call.
- `[review] max_real_calls` (default 6) caps real calls per run, counting every started attempt; reaching it moves the run to `needs_decision`. `decide` may grant `extra_real_calls`. `max_usd` stays a soft per-call cap (ADR-0002 rule 2).
- Leads never commit. The runtime scope-checks the worktree, then commits as `maestro-runtime <maestro@localhost.invalid>` (env for that one git call only). Out-of-scope changes block the commit.
- A lead call that changes no files moves the run to `needs_decision` (`lead_no_changes`) instead of buying another review of the same code. Added after the first real mode-A run spent a second review on unchanged code.

## Real end-to-end runs (`maestro demo --real`, 2026-12-16)
| Run | Result | Calls | Reported cost |
|---|---|---|---|
| A (claude_lead → codex_reviewer), demo dir under `~/.claude/` | `needs_decision` after 2 rounds: Claude Code refuses edits under `~/.claude/` ("sensitive file"), so the lead changed nothing and the reviewer correctly reported the missing implementation. Setup error, not a runtime bug; it showed the run never reports a false `done` | 4 | Claude $0.078; Codex unreported |
| A, demo dir in the system temp dir | `done` in round 1; reviewed SHA = final SHA; lead added `mean()` + test; registered check passed on the frozen candidate | 2 | Claude $0.027 |
| B (codex_lead → claude_reviewer) | `done` in round 1; reviewed SHA = final SHA | 2 | Claude $0.054; Codex unreported |
Observed models: Claude reports `claude-sonnet-5-5`; Codex reports none (`unreported`). Known limit: Maestro working dirs must not be under `~/.claude/` when Claude is a lead.

## Amendments after the P5 independent review (same day)
- The adapter mode (`fake`/`real`) is pinned per run in `routing-vN.json` (`adapters_mode`) at the first submit; config or `MAESTRO_ADAPTERS` changes affect only new runs. The adapter is resolved once per invocation and stored on its row. `[review] max_real_calls` is still read from config at each check.
- Roles are checked (under the pinned mode) before any lead state change and before `resume --restart` requeues anything.
- An `effort_map` entry needs non-empty `flags` from the adapter's allowlist (`adapters.base.EFFORT_FLAGS`) or a `model_id`; anything else is `unconfigured` at config time.
- Claude success requires `type=result`, `subtype=success`, `is_error=false`; anything else (even exit 0, e.g. `error_max_budget_usd`) is `aborted`. Codex accepts only the `final_answer` message of the last completed turn; commentary never counts.
- New failure kinds `launch_failed` and `adapter_error`; any adapter exception still finishes the invocation row as failed.
- The runtime commit stages only the scope-checked paths (literal pathspecs) and verifies the staged index before committing; a mismatch unstages and blocks.
- `demo` exits 0 only for `done`, 2 for any other stop, 1 for errors.
- After these fixes both real demos were re-run: A `done` in round 1 ($0.029), B `done` in round 1 ($0.031). Codex cost and model remain unreported.
