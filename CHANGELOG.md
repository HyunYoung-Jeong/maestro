# Changelog

## 0.6.2 — 2026-12-23

Reviews and their evidence; the state schema is unchanged.

- **Review roles (ADR-0027):** a blind (L0) reviewer is told that check results are withheld on purpose and judges the implementation, logic, tests and verification method; from L1 on reviewers compare the results with every criterion. What each level sees is unchanged.
- **Missing evidence is not a defect (ADR-0027):** candidate findings carry `kind` (`defect` or `missing_evidence`; old records are defects). Only defects go to the lead. Evidence withheld by design never costs a fix round; evidence that is really missing, damaged or for another commit parks the run as `evidence_incomplete`, and recovery makes it again.
- **Evidence is checked in full (ADR-0027 amendment):** replicates, exit codes, metrics, the reproduction table, logs and outputs of any size, hashed outside the write lock; damaged records park the run instead of ending it with an exception. A recovery is pinned to its candidate, its decision never reaches a reviewer, and reviewers from L1 on get the candidate SHA apart from the evidence.
- **One validation per review round (ADR-0027 amendment 2):** later phases, completion, specialists and `result.md` use the validation the round's reviewers got, also after check settings changed and changed back. A recovery makes no lead call, holds every task in mode C, and is not undone by a finding that was dismissed before.
- **Stricter evidence (ADR-0027 amendment 2):** replicates must have files of their own and output lists must be complete; results that are damaged are never shown to a later review phase, a specialist or in `result.md`.
- **Live status pane (ADR-0028):** `flow status RUN --watch` is a short, read-only summary that refreshes itself; `start --run` shows it instead of a one-time JSON dump. The JSON of `status` and `questions` is unchanged. `status --watch`, `tail` and `watch` open the state read-only and create nothing (`no_state` in a project without runs).
- Known issues: see "Known issues" in `docs/CURRENT_STATE.md`.

## 0.6.1 — 2026-12-22

A fix release; the state schema is unchanged.

- **A decision file answers the park's checkpoint question (ADR-0018 amendment):** `flow decide RUN --file` that resolves a park now supersedes the checkpoint question asked for it, so the next drive goes on instead of stopping at `waiting_for_question`; in `parallel` mode it retries a check that could not run. Parks that need their own answer (a ruling, a compute approval, who fixes an integration) keep their question.

## 0.6.0 — 2026-12-22

Data analyses and numerical experiments as runs, without a fork. Every new setting is optional; without them a project behaves as on 0.5.0, and the state schema is unchanged (still 4).

- **Check outputs and metrics (ADR-0022):** `outputs = true` on a check gives it `$MAESTRO_OUTPUT_DIR` outside the checkout; the runtime hashes every file there and validates `metrics.json` (a flat object of numbers and short strings). Reviewers and `result.md` see the metrics and the file list, never the files; a document can cite `validation.results.<i>.metrics.<name>`.
- **Review focus and extra context (ADR-0023):** a review-policy class may list `focus` lines that its reviewers are asked to check (frozen per task, screened for secrets). `[context] extra_dirs` adds folders such as `docs/experiments` to the context bundle.
- **Reproduction (ADR-0024):** `reproduce = {runs, tolerance}` runs a check N times (`$MAESTRO_REPLICATE`) and fails it `not_reproducible` when a metric's exact spread exceeds its tolerance.
- **Data registry (ADR-0025):** `orchestration/data.toml` registers inputs by hash and sensitivity; a check names them (`data = [...]`) and reads `$MAESTRO_DATA_<ID>`; `submit` freezes them and the hashes are checked before and after every check. A check that read private data never shows its log or diagnostics to a model. `flow data [--hash PATH]`.
- **Long checks (ADR-0026):** `detached = true` runs a check in its own process group and checkout; a restarted drive reattaches to it or reads its result, and `flow cancel` stops it. `[compute] budget_seconds` parks a longer check before it runs until a person approves it in the question box.
- **Research profile:** `maestro-template` ships `profiles/research/` (analysis check, review class, experiment ledger, guide) for these features.
- Known issue (from 0.5.0): answering a parked run with `flow decide --file` resolves the park but leaves its checkpoint question open; answer the question with `flow decide RUN --question Q --file` instead.

## 0.5.0 — 2026-12-22

Everything merged after 0.4.5, plus context selection.

- **Context selection (ADR-0021):** a document that reaches a packet as a contract, from the context bundle and from memory is one item that keeps every origin. Optional documents are ranked by explicit reference, relevance to the task, topic and recency instead of path order, so unrelated old decisions no longer fill the budget and push out retrieved knowledge. The lead prompt names what was left out.
- **Unattended runs (ADR-0018):** a parked run asks its own question; an answer from Slack or the terminal alone carries it on (`maestro autopilot`); failed checks go back to the lead that owns them, in `parallel` mode too; disputes and rulings on findings; structured `brief.open_questions` (`required`, `task_ids`, `options`); the two leads of `parallel` mode work at the same time; runtime-managed workers (fake-tested only).
- **Specialist jobs in the plan (ADR-0019)** and a **result report** (`result.md`) next to `metrics.json`.
- **Slack as a conversation with Neon (ADR-0020):** opt-in with `[slack] voice`; Neon's reading of a free answer is only a proposal that the person confirms with a click. Known limits (ADR-0020): an exact option reply such as `A` still decides at once, and the voice setting is read when a message is handled, not when it arrived.
- **Studio:** Maestro checks an app's pane before every Enter.
- **Upgrading:** the state schema is now 4 and there are no migrations: finish runs in progress, then move `.maestro/state.sqlite3*`, `.maestro/runs/` and `.maestro/memory/` aside. An untagged decision now reaches a packet only when it fits the task; `topic: global` makes one always eligible (still within the budget), and a rule a task must follow belongs in `decision_refs`, a contract ref or the brief.

## 0.4.5 — 2026-12-20

Found by the first real interactive fix loop (ADR-0014 amendment).

- **Typed follow-ups are submitted:** Codex took a typed message and its Enter as a paste and never sent it, so a round-2 lead call timed out. Maestro pauses before Enter and presses it again while the message is still in the input box.
- **Claude reviewers read their prompt in their packet dir:** no `--add-dir`, which Claude Code 2.1.353 asks about for each new folder.
- **Trust once:** the trust hint for a review folder says to trust the `maestro-studio` folder itself once; `drive` now shows a background review's notes (such as a trust prompt) instead of waiting silently.

## 0.4.4 — 2026-12-20

The smaller findings from the independent review of v0.4.2.

- **Context requests (F-14):** a request is checked before any memory is read, so a refused request gets no memory grant; memory scopes use the concrete role (`claude_lead`, `codex_reviewer`); a new verdict on the same request gets its own record.
- **Plans (F-20):** `submit` refuses a review budget smaller than every phase of every required slot, instead of parking the run after the lead call; `specialist_jobs` in a plan says to use `flow specialists --submit`.
- **Slack (F-19):** a reply in a question's thread that contains "status" or "보고" stays with the question.
- **Studio (F-21, F-22):** `studio.json` and the pane state files are written atomically; `start --drive` refuses (`console_busy`) when a command is still running in the console pane.
- **Reports (F-22):** `reviews` shows each job's `cost_usd` as the CLIs reported it, instead of a fixed "unmeasured".
- **Config (F-17):** `doctor` reports a `[runtime] extras` entry that is not installed; `policy.allow_unverified_effort` must be `false` (it was ignored).
- **Docs (F-15):** the runtime also requires `semantic-memory` (ADR-0001 C10 amendment).
- **Upgrading:** a plan whose `max_review_calls` is below its per-round need is now refused at `submit`; raise it.

## 0.4.3 — 2026-12-20

Fixes from an independent review of v0.4.2 (Gemini via agy).

- **Review loop (ADR-0015):** only `blocking` and `major` findings force a fix round; `minor` ones are reported. A finding retracted by a later review phase needs no answer or fix. When the registered checks fail, the lead gets a fix call with the failing output, instead of `drive` re-checking the same commit. A lead that commits its own in-scope work is accepted.
- **Interactive controller:** a lead's round-2 prompt is readable by Claude (`--add-dir` covers the task's attempts); an end of turn that arrives while Maestro waits out a menu no longer completes the next turn; an app that exits while showing a menu fails the call at once; the menu and usage-limit checks match only real footer and banner lines, not code on screen; `drive` waits for interactive reviews by the interactive timeout, and a review's JSON follow-up shares its deadline; `resume --restart` settles an interrupted interactive review and stops its app.
- **Reviewer sandbox (ADR-0017):** reviewers can no longer read common credential folders (`~/.ssh`, `~/.aws`, `~/.gnupg`, ...) or the other provider's settings; an interactive Codex reviewer can no longer write what steers later Codex sessions (`~/.codex/AGENTS.md`, `config.toml`, rules, skills, hooks). The network stays reachable.
- **Upgrading:** finish or cancel runs in progress first; the lead slot count changed (ADR-0015 amendment).
- **Tests and docs:** the template tests no longer need `slack_sdk`; `pytest` now runs the package tests too; `doctor` labels and the real-call total corrected (P1–P4's 31 calls had been left out).

## 0.4.2 — 2026-12-19

- An interactive call fails at once (as `aborted`, with the app's message) when the app's pane shows that it hit its usage limit, instead of waiting for the interactive timeout. The trust hint also recognizes Claude's "Trust this repository?".

## 0.4.1 — 2026-12-19

- The studio starts Claude Code and Codex idle when it opens (no prompt, no model call), so a new repository's trust prompt appears right away instead of holding up the first run (ADR-0014 amendment).
- Interactive follow-ups wait while the app shows a menu (Codex's rate-limit or update menu, a permission dialog) and tell you to answer it, instead of typing into the menu.

## 0.4.0 — 2026-12-19

- The studio: `maestro start --studio [--drive RUN_ID]` opens a window with Antigravity as conductor, the Claude Code and Codex apps, and a console (ADR-0014).
- Interactive controller: plan tasks with `"controller": "interactive"` run their lead and reviews in the real apps in the studio's panes (end of turn from Claude's Stop hook and Codex's notify program). Reviews keep the OS sandbox and finding checks. New `[review] interactive_timeout_seconds` (default 1800). `maestro demo --real --interactive`.
- README no longer claims that Gemini drafts the brief and plan: a human or their agent writes them.

## 0.3.1 — 2026-12-19

- `maestro start --run` on an existing session now adds a window for that run (named by its run id) and switches to it, instead of re-attaching panes that followed the previous run. Earlier windows, and a `drive` running in them, are left alone (ADR-0013 amendment).

## 0.3.0 — 2026-12-18

- Live panes: `maestro tail RUN --adapter claude|codex` follows a provider's model calls in a run as they happen, and `maestro start --run RUN` shows Claude and Codex side by side (ADR-0013). Claude calls now use `--output-format stream-json --verbose`.
- Memory M2: `HierarchicalMemoryProvider` (`provider: tree` in `memory-policy.yaml`, optional `tree:` settings), passing the same API v1 contract as the File provider (ADR-0012). The File provider stays the default: on the P10 benchmark the tree did not beat it.
- Memory M5: comparison harness `scripts/p10/memory_bench.py` (whole corpus / File / Tree on a labelled fixture and synthetic 100–10000 corpora); results in `docs/benchmarks/p10/`.
- File provider: metadata `source_id`, `kind`, `title` and `locator` must be strings.
- State DB schema unchanged (v3): `.maestro/` state from 0.2.0 keeps working.

## 0.2.0 — 2026-12-18

- Real Slack transport: `maestro slack serve` (Socket Mode in, Web API out), optional extra `pip install 'maestro-runtime[slack]'`, tokens from the login Keychain or environment (ADR-0011). Verified with a phone round trip on a test workspace; an independent Codex review's 12 findings are fixed.
- State DB schema v3 (Slack outbox columns and a `failed` state): an existing `.maestro/` state database fails with `schema_outdated` and must be recreated.
- `maestro-template` v0.2.0 pins this release; its `AGENTS.md` now walks a coding agent through initializing a project, with example request/brief/plan files that a test submits on this runtime.
- Template `[runtime] extras` (for example `["slack"]`): `./dev/bootstrap` installs and verifies the runtime's optional dependencies.

## 0.1.1 — 2026-12-18

- Licensed under the MIT License (`LICENSE`); `license = "MIT"` in all three packages (PEP 639, build requirement `setuptools>=77`).
- No functional changes from 0.1.0. `maestro-template` v0.1.1 pins this release and carries the same license.

## 0.1.0 — 2026-12-18

First tagged release of the Maestro runtime (`maestro-runtime`, `maestro-memory-interface`, `maestro-semantic-memory`, all 0.1.0). Pre-alpha: interfaces and state may change, and there is no state migration yet (an older `.maestro/` state database fails with `schema_outdated` and must be recreated). New projects start from [maestro-template](https://github.com/HyunYoung-Jeong/maestro-template), which pins this release.

Every capability is labelled **real** (verified with the installed CLI or service), **fake** (fake adapter or fixture) or **unverified**; see `docs/MVP_ACCEPTANCE.md` and `docs/TEST_RESULTS.md`.

### Runtime
- Run state machine, frozen artifacts with hashes, write-once decisions committed by the runtime, brief v2 / plan v3 schemas (ADR-0003).
- Review loop with independent review slots; modes A (Claude lead, Codex review) and B (Codex lead, Claude review) — **real** (ADR-0005, ADR-0006).
- Mode C: parallel tasks in their own worktrees, `flow ready`, integration branch, cross review, worker scope checks, risk-based review policy, dual-perspective and two-pass blind review — **real** run of mode C; the policy features are **fake** (ADR-0008).
- Reviewer OS isolation with `sandbox-exec` on macOS — **real** canary probes (ADR-0008).
- Question box, decisions with exactly-once resume, reports, `watch`, `cancel`, `start` (tmux), fake Slack bridge — **fake**; real Slack is **unverified** (ADR-0007).
- Gemini specialists via `agy`: Neon (question classification, report drafts), Carbon (advice, documents behind a Claude + Codex review gate), Hydrogen (operations, fallback) — **real** at effort `low` (ADR-0009).
- `flow drive`: headless A/B/C runs, one drive per run, no repeated provider calls; `metrics.json` at terminal states with unmeasured values `null` plus a reason (ADR-0010).
- `flow doctor`: CLI versions, capabilities, models, sandbox, install origin and pin checks; `--auth` checks the agy sign-in.

### Memory
- Provider API v1 and its contract suite; `FileMemoryProvider` with SQLite FTS5 (trigram + unicode61) including Korean search — **fake** with real SQLite (ADR-0004).

### Install
- Pinned install for derived projects through the template's `dev/bootstrap` (pin, `--dev`, `--release`), with verification, atomic switching, error classes and credential redaction — **real** install, upgrade and rollback from GitHub (ADR-0010).

### Known gaps
Real Slack round trip, iTerm2 `-CC` GUI, a scheduler for periodic reports, Gemini roles above effort `low`, model comparisons with repeated samples, Korean manuscript quality, and the memory extension (P10). Codex and agy report no cost; agy reports no observed model.
