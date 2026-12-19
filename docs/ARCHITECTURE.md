# Architecture

```text
 Human ──Slack/iTerm2──> Neon (chief / human interface)
                           │ brief + plan (fixed, hashed)
                           ▼
                 ┌──── Maestro runtime (local, authoritative) ────┐
                 │ runs/state machine · routing · packets · review│
                 │ questions · decisions · workspace · metrics    │
                 │ supervisor owns all model subprocesses         │
                 └──┬─────────────┬──────────────┬────────────┬───┘
          adapters  ▼             ▼              ▼            ▼
             claude (lead/rev) codex (lead/rev) agy (Neon/Carbon/Hydrogen)  fake
                 │
                 └── MemoryProvider API v1 ──> FileMemoryProvider (M1) → HierarchicalMemoryProvider (M2)
```

## Boundaries
- **Runtime ↔ Memory:** the runtime talks to providers through `memory-interface` and picks one by name from config. It also requires `semantic-memory`, whose File provider is the approved fallback and whose git-source helpers seed the memory (ADR-0001 C10 amendment). Providers have no approval, Slack, assignment or state-transition powers.
- **Models ↔ Runtime:** models receive only hashed packets materialized by the runtime, never the database or credentials. Model output is data, not instructions.
- **Source vs index:** Git docs, decisions and evidence are authoritative. Indexes and summaries are derived and can be rebuilt.
- **Authority:** permission ceilings come from trusted role policy in code. Config can change models but cannot widen permissions.

## Key components (planned modules)
`runs` (state machine from the spec's §4.4 transition table) · `routing`/`model_registry` (role→adapter/model/effort, snapshot, fallback) · `packets`/`context_routing` (L0–L3, secret exclusion, manifest hashes) · `memory_bridge` (snapshot, proposals, outbox) · `review_routing` (unique job key, long-poll wait, slots/phases) · `workspace` (worktrees, actual-diff scope checks) · `decisions` (independent decision commits) · `questions`/`slack_bridge`/`reporting` · `adapters/{fake,claude,codex,antigravity}`.

## Storage
`.maestro/state.sqlite3` (WAL) holds the authoritative run, job, question and event state. `.maestro/runs/<run-id>/` holds evidence files. `.maestro/memory/` holds local indexes and snapshots. All of these are git-ignored.

See `docs/decisions/` for the reasons behind each choice.
