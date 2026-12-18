# Maestro

Maestro is a model-agnostic **multi-LLM orchestration runtime**. A chief orchestrator (Gemini via Antigravity CLI) turns a human request into a fixed brief and plan. Two equal execution leads, Claude Code and Codex, implement and review each other's work. Specialist roles help: a strategic advisor/academic writer and an operations assistant. A separate memory engine supplies project context through a common provider interface.

> **Status: pre-alpha.** Interfaces and state formats may still change between releases. Every capability is labelled **real** (verified against the installed CLI or service), **fake** (verified with a fake adapter) or **unverified**: see [docs/MVP_ACCEPTANCE.md](docs/MVP_ACCEPTANCE.md).

## What it does
- **Lead and review loop:** one model implements, the other provider reviews the exact commit, findings are fixed and re-reviewed until done or a stop. Modes: `claude_lead`, `codex_lead`, and `parallel` (both lead separate tasks and cross-review). Runs on the real Claude Code and Codex CLIs.
- **Isolation:** reviewers work on frozen packets under macOS `sandbox-exec`; every run, decision and artifact is recorded with hashes.
- **Questions and approvals:** a blocked task asks a question; you answer in the terminal or from your phone over Slack, and the run resumes exactly once.
- **Specialists:** Gemini roles for routing questions and reports, advice and document drafts (behind a Claude + Codex review gate), and operations.
- **Memory:** project context from Git-tracked docs and decisions through a provider API. The File provider (keyword/FTS search) is the default; an experimental hierarchical provider (`provider: tree`) passes the same contract but has not beaten it on [our benchmark](docs/benchmarks/p10/README.md).

## Start a project
New projects start from [maestro-template](https://github.com/HyunYoung-Jeong/maestro-template), which pins an exact Maestro release and installs it with `./dev/bootstrap`. Its `AGENTS.md` lets a coding agent (Claude Code or Codex) initialize the project for you and stops at the steps that need your decision: models and spending, Slack, and pushing.

## Try it (fake adapters, no accounts needed)

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e . -e packages/memory-interface -e packages/semantic-memory
.venv/bin/maestro demo --fake                         # Claude leads, Codex reviews
.venv/bin/maestro demo --fake --execution codex_lead  # Codex leads, Claude reviews
.venv/bin/python -m pytest tests packages -q
```

The demo creates a small example repo in a temp dir, runs implement → review (finds a planted bug) → fix → re-review → done, and prints a JSON summary. `maestro demo --real` does the same on the real CLIs and makes paid calls.

## Watch the agents work
`./dev/flow start --run <run_id>` opens a tmux session with four panes: Claude's and Codex's calls streamed live (`./dev/flow tail <run_id> --adapter claude|codex`), the run's events, and its status and questions. Opening it never starts anything; run `./dev/flow drive <run_id>` to drive the run.

## Slack (optional)
`pip install 'maestro-runtime[slack]'` (or `extras = ["slack"]` in the template's `[runtime]` pin), then run `maestro slack serve` next to a run. It uses Socket Mode, reads its tokens from the macOS Keychain, and only accepts answers from the approver and DM you configure.

## Requirements
macOS, Python ≥ 3.11, git, SQLite with FTS5, and the CLIs `claude`, `codex` and `agy`, each logged in with your own account. tmux and iTerm2 for the optional session layout; a Slack app for optional remote approvals.

## Repositories
| Repo | Role |
|---|---|
| `maestro` (this repo) | Runtime package `maestro-runtime` and the memory packages (`packages/memory-interface`, `packages/semantic-memory`) |
| [`maestro-template`](https://github.com/HyunYoung-Jeong/maestro-template) | Template for new projects: pins a Maestro release and installs it into a project-local tool environment |

## Documentation
- [Project overview](docs/PROJECT_OVERVIEW.md) · [Architecture](docs/ARCHITECTURE.md)
- [Capabilities and their verification](docs/MVP_ACCEPTANCE.md) · [Changelog](CHANGELOG.md)
- [Decision records](docs/decisions/)
- Contributing with a coding agent: [AGENTS.md](AGENTS.md)

## License
MIT. See [LICENSE](LICENSE).
