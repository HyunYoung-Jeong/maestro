# Maestro

Maestro is a model-agnostic **multi-LLM orchestration runtime**. A human (or the coding agent they work with, for example the Antigravity conductor in the studio) turns a request into a fixed brief and plan; Maestro freezes and enforces them. Two equal execution leads, Claude Code and Codex, implement and review each other's work. Specialist roles help: a strategic advisor/academic writer and an operations assistant. A separate memory engine supplies project context through a common provider interface.

> **Status: pre-alpha.** Interfaces and state formats may still change between releases. Every capability is labelled **real** (verified against the installed CLI or service), **fake** (verified with a fake adapter) or **unverified**: see [docs/MVP_ACCEPTANCE.md](docs/MVP_ACCEPTANCE.md).

## What it does
- **Lead and review loop:** one model implements, the other provider reviews the exact commit, findings are fixed and re-reviewed until done or a stop. Modes: `claude_lead`, `codex_lead`, and `parallel` (both lead separate tasks and cross-review). Runs on the real Claude Code and Codex CLIs.
- **Isolation:** reviewers work on frozen packets under macOS `sandbox-exec`; every run, decision and artifact is recorded with hashes.
- **Questions and approvals:** a blocked task, a spent budget, failed checks or a required `brief.open_questions` item asks a question; you answer in the terminal or from your phone over Slack, and the autopilot carries the run on by itself (`maestro slack serve` or `maestro autopilot`), telling you when work really resumed and how it ended.
- **Recovery and parallel work:** failed checks go back to the lead that owns them (in `parallel` mode only that task's lead); the two leads of `parallel` mode work at the same time; a lead can hand bounded sub-tasks to runtime-managed workers (`maestro-delegate.json`).
- **Result report:** every run that ends or parks gets `.maestro/runs/<run>/result.md` next to `metrics.json`.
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
`./dev/flow start --run <run_id>` opens a tmux session with four panes: Claude's and Codex's calls streamed live (`./dev/flow tail <run_id> --adapter claude|codex`), the run's events, and a status board that refreshes itself (`./dev/flow status <run_id> --watch`: state, reviews, open questions, the next command). Opening it never starts anything; run `./dev/flow drive <run_id>` to drive the run.

**The studio** (`./dev/flow start --studio`) shows the real apps instead: Antigravity (agy) as the conductor you talk to, Claude Code and Codex in their own panes, and a console where `drive` runs (`--studio --drive <run_id>` starts it there). A plan task with `"controller": "interactive"` runs its lead and its reviews in those apps, with the same scope checks, OS-sandboxed reviews and finding checks as background calls. The apps use your own CLI setup and folder trust: the studio starts Claude Code and Codex idle when it opens, so a new repository's trust prompt shows up right away in each pane (answer it there; no model call is made). If an app shows a menu later (Codex's rate-limit or update menu), Maestro waits for you to answer it before typing its next message; interactive calls report no cost, so they are limited by `[review] interactive_timeout_seconds` and the run's call and round caps (ADR-0014). Try it with `maestro demo --real --interactive`.

## Slack (optional)
`pip install 'maestro-runtime[slack]'` (or `extras = ["slack"]` in the template's `[runtime]` pin), then run `maestro slack serve` next to a run. It also runs the autopilot, so an answer from your phone alone resumes the run. It uses Socket Mode, reads its tokens from the macOS Keychain, and only accepts answers from the approver and DM you configure. With `[slack] voice = "human_interface"` in `orchestration/config.toml`, Slack becomes a conversation with Neon (Gemini): it writes every message in plain Korean, answers whatever you say from the run records, and reads an answer in your own words: it shows which option it understood with one confirm button, and only your click decides (ADR-0020).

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
