# ADR-0004 — FileMemoryProvider (P3) design choices

- Date: 2026-12-16 · Status: **provisional** (same terms as ADR-0003)

| # | Topic | Choice |
|---|---|---|
| F1 | Source bytes | Read only from Git objects (`ls-tree` + `cat-file`, argument arrays). A locator must name a regular blob (no symlink, submodule, `..`, absolute path). Bytes are verified by sha256 on seed/stage/ingest/commit/rebuild, not on every retrieval (Git objects at a pinned commit are immutable unless history is rewritten and gc'd) |
| F2 | Storage | Two SQLite files: `catalog.sqlite3` is authoritative (metadata, links, snapshots, proposals, receipts, traces) and is never rebuilt; `index.sqlite3` is derived and `rebuild()` recreates it from Git + catalog (MEM-09). A missing or corrupt index makes ranked retrieval `unavailable`, never "0 results" |
| F3 | Leak-free ranking | Each request builds in-memory FTS5 tables from the **permitted** chunks only, so bm25 stats, counts and traces never see forbidden sources. Cost: re-tokenization per request (marked `ponytail:`; persistent per-grant indexes are the upgrade path if this gets slow) |
| F4 | Tokenizers | `unicode61` + `trigram` by default (configurable; part of `index_version`). Terms under 3 chars get a unicode61 prefix query. Terms with symbols go to trigram only, to avoid silent wrong hits (`∇·u` → `u`). A documented miss: a 2-char term inside a longer Korean word (`조건` in `경계조건은`) |
| F5 | Runtime-only methods | `seed()` (bootstrap at local revision 1), `stage(record, commit)` (outbox step before ingest), `rebuild()`, `trace()`. These are outside API v1 and not callable by models |
| F6 | Divergences from the fake | Ingest needs a real `source_commit`; unverifiable bytes → `source_bytes_unverified`; FTS ranking instead of substring matching; conflict notes in `coverage_notes`; links are versioned per local revision and also derived from Markdown links and decision-ID mentions |
| F7 | `catalog_from_docs` defaults | Default trust `observed` for every kind (never `user_decision` unless the policy says so). Revisions start at 1. Non-decision IDs are the path under `docs/` without `.md`. Only regular `.md` files |
| F8 | Contract suite change | `stage(record)` may return a commit token that the checks pass as `source_commit`; `None` keeps the fake's `"commit-1"`. No assertion changed |

## Amendments after the P3 independent review (same day)
| # | Change |
|---|---|
| F9 | The search corpus and conflict notes use grant ∩ active ∩ request scope, built before FTS. Required refs are still looked up by grant alone (ADR-0003 M5). Conflict notes never name a source that isn't returned |
| F10 | Links belong to the source revision that produced them, so traversal uses only links from revisions pinned in the snapshot (replaces the "links per local revision" part of F6) |
| F11 | `trace(trace_ref, grant)`: trace ids are derived from project, snapshot, request and grant, and reading a trace needs the same valid grant |
| F12 | Every catalog write is checked and published under one `BEGIN IMMEDIATE`. The lock is held during Git reads (fine for one local writer, marked `ponytail:`) |
| F13 | The index stores a per-source chunk digest, so a missing or altered chunk makes retrieval `unavailable` |
| F14 | A snapshot is tied to its `index_version`: a query from another tokenizer config returns `unavailable` (refusal chosen over re-pinning, for simplicity). Required-only lookups still work |
| F15 | Git runs with no inherited `GIT_*` variables, `GIT_NO_REPLACE_OBJECTS=1`, and no system or global config |
| F16 | Required refs are checked (presence, budget) before the index is touched, so BLOCKED wins over `unavailable`. FTS errors become `unavailable`, never an empty success. `rebuild()` reports write failures |

## Decision on F6 (2026-12-16, confirmed by the human)
Ingest always requires `source_commit`; `approved_local_revision` alone is rejected with `source_commit_required`. This is now a **contract rule** (`check_ingest_requires_source_commit`) that every provider must pass, and the fake was changed to match, so F6 is no longer a divergence. Reason: spec §4.9 has the runtime confirm the source commit and hash before ingest, and the memory bridge's outbox only ingests after that check, so no runtime path loses anything.
