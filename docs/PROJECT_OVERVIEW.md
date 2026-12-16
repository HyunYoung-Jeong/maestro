# Project Overview

**Goal.** A reusable, domain-neutral runtime for building apps, games, hackathon entries and research experiments with several LLMs. The project domain is chosen per derived project and is never built into the core.

## Principles
Model- and provider-agnostic · role-based model routing · dual-lead architecture (Claude Code ≡ Codex) · persistent shared project memory · adaptive semantic memory · context engineering (levels L0–L3) · independent cross-provider review · human-in-the-loop (local + Slack) · modular, extensible packages.

## Roles (defaults, all configurable)
| Role | Default | Does |
|---|---|---|
| Chief Orchestrator / Human Interface | Gemini 4 Neon (`agy`) | Turns requests into specs, plans and assignments, classifies questions, reports to the human |
| Strategic Advisor / Academic Writer | Gemini 4 Carbon | Gives architecture and research advice, writes Korean papers and reports from verified evidence |
| Operations Assistant | Gemini 4 Hydrogen | Summarizes logs, indexes documents, drafts reports |
| Execution leads | Claude Code (Opus 5.5) ≡ Codex (gpt-6.3-astra) | Plan, implement, delegate and integrate. Each reviews the other's work |
| Workers | Sonnet/Haiku, Codex subagents | Scoped implementation and read-only research |
| Local runtime | Maestro | Holds the authoritative state, permissions, budgets, verification, review jobs and resume |

Model names are initial preferences, not guarantees. Each one is verified against the installed CLI (Step 0).

## Execution modes
MVP: A `claude_lead`, B `codex_lead`, C `parallel`. Later: D `independent`, E `competitive`.

## Memory
The authoritative memory is the Git-tracked docs, decisions and handoffs, plus the runtime's evidence and events. The memory engine only provides a rebuildable index behind `MemoryProvider` API v1. It ships first as a File provider (M0/M1) and then as a Hierarchical provider (M2). Graph (M3), adaptive evolution (M4) and SABER (M6) come later.
