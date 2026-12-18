# Maestro

Maestro is a model-agnostic **multi-LLM orchestration runtime**. A chief orchestrator (Gemini via Antigravity CLI) turns a human request into a fixed brief and plan. Two equal execution leads, Claude Code and Codex, implement and review each other's work. Specialist roles help: a strategic advisor/academic writer and an operations assistant. A separate memory engine supplies project context through a common provider interface.

> **Status: pre-alpha (phases P0–P10 done).** The run/review loop works end to end with fake adapters, and modes A and B have also completed on the **real** Claude Code and Codex CLIs (`maestro demo --real`, which makes paid calls). Questions, reports and Slack approval work with a fake Slack bridge; Parallel mode C and multi-phase blind review run on fakes; real reviewers run under macOS `sandbox-exec` isolation. Gemini specialists (Neon for questions and reports, Carbon for advice and documents behind a Claude + Codex review gate, Hydrogen for operations) have run on the real `agy` CLI. Mode C has run on the real CLIs, and new projects are created from [maestro-template](https://github.com/HyunYoung-Jeong/maestro-template), which pins this runtime and installs it with `./dev/bootstrap`. Real Slack (`maestro slack serve`, `pip install 'maestro-runtime[slack]'`) has completed a question → thread reply → button → resume round trip on a phone; see [docs/MVP_ACCEPTANCE.md](docs/MVP_ACCEPTANCE.md). Memory: the File provider (keyword/FTS search) is the default; an experimental hierarchical provider (`provider: tree` in `orchestration/memory-policy.yaml`) passes the same provider contract but did not beat File on the P10 benchmark ([docs/benchmarks/p10](docs/benchmarks/p10/README.md); `scripts/p10/memory_bench.py` reproduces it). See [docs/CURRENT_STATE.md](docs/CURRENT_STATE.md) and [docs/TEST_RESULTS.md](docs/TEST_RESULTS.md). Every capability is labelled **real** (verified against an installed CLI), **fake** (verified with a fake adapter), or **unverified**.

## Try it (fake adapters, no accounts needed)

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e . -e packages/memory-interface -e packages/semantic-memory
.venv/bin/maestro demo --fake                         # mode A: Claude leads, Codex reviews
.venv/bin/maestro demo --fake --execution codex_lead  # mode B: Codex leads, Claude reviews
.venv/bin/python -m pytest tests packages -q
```

The demo creates a small example repo in a temp dir, runs implement → review (finds a planted bug) → fix → re-review → done, and prints a JSON summary.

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
