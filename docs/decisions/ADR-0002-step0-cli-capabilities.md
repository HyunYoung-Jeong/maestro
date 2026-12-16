# ADR-0002 — Step 0/1 measured CLI capabilities and adapter rules

- Date: 2026-12-16 · Status: accepted · Evidence: `scripts/step0/probe.py`, `scripts/step0/baseline.py` (raw output in git-ignored `.maestro/step0/`)
- Versions: Claude Code 2.1.348 · codex-cli 0.177.4 · agy 1.5.31 · macOS 26.6.2
- Fixtures: throwaway temp git repos with canary tokens only. Cheap settings: Claude `sonnet`/effort low, Codex `gpt-6.3-astra`/`model_reasoning_effort=low`, agy `gemini-4-hydrogen-low`. About 27 real calls (within ADR-0001 D4). Claude list-price cost reported ≈ $1.9.

## Support matrix (all **real** unless noted)

| Capability | Claude Code | Codex | agy (Gemini) |
|---|---|---|---|
| Headless structured output | ✅ `-p --output-format json --json-schema` → `structured_output` | ✅ `exec --json --output-schema FILE` (final `agent_message` text is the JSON) | ✅ `--output-format json --json-schema` → `structured_output` |
| Session id | ✅ pre-assign `--session-id <uuid>` | ✅ `thread.started.thread_id` | ✅ `conversation_id` |
| Headless resume, same context | ✅ `--resume <id>` recalled the value | ✅ `exec resume <thread_id>` recalled it | ✅ `--conversation <id>` recalled it |
| Actual model reported | ✅ `modelUsage.<id>.canonicalModel` | ❌ not in `--json` (self-report only) → `unreported` | ❌ not in JSON (self-report only) → `unreported` |
| Effort reported | ❌ → `unreported` | ❌ | ❌ |
| Usage / cost | ✅ tokens + `total_cost_usd` (list-price estimate) | tokens only (`turn.completed.usage`) | tokens only (`usage`) |
| Effort selection | `--effort` | `-c model_reasoning_effort=…` (deprecated flag, works) | **model-ID suffix** (`gemini-4-carbon-high`). `--model X-low --effort high` is a hard error (rc=1) |
| Global user instructions blocked | ✅ `--safe-mode --strict-mcp-config` + `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (global CLAUDE.md, hooks and project CLAUDE.md all absent; context dropped from 31k to 6.5k tokens) | ❌ `--ignore-user-config --ignore-rules` still loads `~/.codex/AGENTS.md`. ✅ A temp `CODEX_HOME` with a **symlinked** `auth.json` authenticates and replaces the global file | ✅ no global instructions found (an earlier "graphify" hit was a false positive induced by the prompt) |
| Project instruction files | blocked by `--safe-mode` | **always loaded** (AGENTS.md) | **always loaded and obeyed** (AGENTS.md, GEMINI.md) |
| Read-only reviewer: no write | ✅ by tool removal (`--tools Read,Grep,Glob`, `--permission-mode dontAsk`) | ✅ `-s read-only`. Writes were rejected via the approval path in exec | ✅ `--mode plan --sandbox` + `--settings` `permissions.deny` |
| No network | indirect (no shell tool) — unverified as a sandbox property | curl not executed (rejected) | not executed |
| Cross review (Step 1) | ✅ reviewed the Codex diff → `findings: []` | ✅ reviewed the Claude diff → `findings: []`. With an empty diff (a failed author run), it correctly returned 2 blocking findings | n/a |

**Not yet measured:** subagent/worker event observation (both leads), interactive controllers, background-completion notification, Agent Teams panes, Carbon/Neon structured output at high effort, Slack.

## Adapter rules derived from the measurements
1. **Claude:** variadic flags (`--tools`, `--allowedTools`, …) swallow a following prompt. Always put `--` before the prompt.
2. **Claude:** `--max-budget-usd` is soft. A cheap task overshot $0.50 → $1.26 (`subtype: error_max_budget_usd`, `is_error: true`) yet still produced a valid diff. The runtime must (a) never treat `is_error` as success or as "no changes", (b) verify the actual diff independently, and (c) enforce budgets from its own accounting.
3. **Claude leads also need a lean context.** Without `--safe-mode`, the user's plugins, skills and MCP added about 300k cache-creation tokens over 5 turns. Leads run with `--safe-mode --strict-mcp-config` plus explicit trusted prompts unless a project opts in.
4. **Codex:** reviewers run with `CODEX_HOME=<temp dir holding only a symlink to auth.json>`, `--ignore-user-config --ignore-rules --ephemeral -s read-only`. Codex prints approval-reviewer hints on stderr even with `--ignore-user-config` (harmless; ignore).
5. **All:** reviewers and specialists run in a runtime-materialized packet directory with no AGENTS.md, GEMINI.md or CLAUDE.md, and never inside the repo checkout. Project instruction files are injection vectors (agy obeyed canary rules even in structured mode).
6. **agy:** map internal effort → model-ID suffix in `models.yaml` `effort_map`. Never pass a conflicting `--effort`. The prompt must be attached as `-p=<prompt>`. Always pass `--print-timeout`. Carbon has no `xhigh` → internal `extra` is `unsupported` for Carbon.
7. **Leak tests** must use verbatim-quote prompts that never name the marker. A "do you see word X" prompt gives false positives.
8. Observed model and effort default to `unreported` for Codex and agy. Requested values are always recorded.
