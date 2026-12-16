# Maestro

Maestro is a model-agnostic **multi-LLM orchestration runtime**. A chief orchestrator (Gemini via Antigravity CLI) turns a human request into a fixed brief and plan. Two equal execution leads, Claude Code and Codex, implement and review each other's work. Specialist roles help: a strategic advisor/academic writer and an operations assistant. A separate memory engine supplies project context through a common provider interface.

> **Status: pre-alpha, Phase P0 (repository setup).** Nothing is runnable yet. See [docs/CURRENT_STATE.md](docs/CURRENT_STATE.md) for what exists. Every capability is labelled **real** (verified against an installed CLI), **fake** (verified with a fake adapter), or **unverified**.

## Repositories

| Repo | Role |
|---|---|
| `maestro` (this repo) | Runtime Python package `maestro-runtime`, memory packages (`packages/memory-interface`, `packages/semantic-memory`), and Maestro's own development docs |
| `maestro-template` (planned) | GitHub template repository for new projects. It pins an exact `maestro` commit and installs it into a project-local tool environment |

## Requirements (planned)

macOS, iTerm2, tmux, Python ≥ 3.11, SQLite with FTS5, and the CLIs `claude`, `codex`, `agy`, each logged in with your own account. Slack is optional, for remote human-in-the-loop decisions.

## Documentation

- [Project overview](docs/PROJECT_OVERVIEW.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Implementation plan](docs/IMPLEMENTATION_PLAN.md)
- [Current state](docs/CURRENT_STATE.md) · [Test results](docs/TEST_RESULTS.md)
- [Decision records](docs/decisions/) · [Work handoffs](docs/handoffs/)
- Agent instructions: [AGENTS.md](AGENTS.md)

Two private design specifications are kept local only and are git-ignored. This repository must build, install and test without them.
