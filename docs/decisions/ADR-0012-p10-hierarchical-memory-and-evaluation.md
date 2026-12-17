# ADR-0012 — P10: hierarchical memory (M2) and the comparison harness (M5)

- Date: 2026-12-18 · Status: **accepted for implementation** (P10 is optional; the File provider stays the default)

## Context
P10 was moved out of the MVP (IMPLEMENTATION_PLAN §7.3). The memory spec's M2 goal is a semantic tree
with bounded retrieval and lexical fallback that passes the same API v1 contract as M1. Its M5 goal for
this release is a minimal, reproducible M1 vs M2 comparison (groups B and D), not a claim of improvement.

## Decisions
| # | Topic | Choice |
|---|---|---|
| T1 | Shape | `HierarchicalMemoryProvider` subclasses `FileMemoryProvider`. Catalog, snapshots, ingest, proposals, grants, required refs and traces are unchanged; only ranking differs. `provider_id = "tree"`. The whole contract suite must pass unchanged (MEM-10) |
| T2 | Tree | A derived index per published local revision in `index.sqlite3` (rebuildable, MEM-09): root → kind → path directories → keyword splits when a node has more than `max_children`. One primary parent, acyclic, every source reachable; validated before publish (MEM-13). Deterministic: the same sources and settings give the same tree |
| T3 | No leaks | Node descriptors (title, headings, keywords) are computed per request from the **permitted, active, in-scope** descendants only, like ADR-0004 F3. A node with no permitted descendant does not exist for that request: no label, score, count or trace entry (MEM-03) |
| T4 | Retrieval | Required refs first (unchanged). Then a bounded beam: children ranked by FTS over descriptors (beam width, max depth, max visited nodes); the leaves' sources are ranked by the File provider's chunk FTS. Wrong-branch recovery: if the beam finds no source matching the query, widen the beam and backtrack within the visit cap; then a global lexical fallback (the File ranking over the same corpus), reported in `fallback_reason` and `coverage_notes`. Metrics: `visited_nodes`, `beam_width_used`, `fallback`, `model_calls` |
| T5 | Models | An optional reranker callback (for Hydrogen) is off by default, counts against `budget.max_model_calls`, and on failure the deterministic order stands with a note. No model is needed for any test |
| T6 | Config | `orchestration/memory-policy.yaml`: `provider: tree` and an optional `tree:` table (`beam_width`, `max_depth`, `max_children`, `max_visited`, `fallback`). The values are initial assumptions, to be tuned with the harness |
| E1 | Harness | Groups A (whole permitted corpus when it fits the token budget, else `unavailable`), B (File), D (Tree); C and E are `unsupported` with a reason. Same corpus, queries, grants and budgets for every group |
| E2 | Corpora | A small hand-labelled fixture (app module, numerical knowledge, superseded decisions, failure notes, Korean/English mixed terms, no-answer, conflicting records, forbidden sources) and synthetic corpora at 100/1000/10000 sources with recorded seed, topic distribution and duplicate ratio. Synthetic and real-project results are reported separately |
| E3 | Metrics | Recall@k, Precision@k (with the number actually returned), mandatory coverage, provenance accuracy, retrieval cost (visited nodes, candidates), indexing cost (build time, index size), latency p50/p95 cold/warm, safety (forbidden refs returned: must be 0), robustness (wrong-branch and no-answer sets). A zero denominator or an unmeasured value is `null` with a reason |
| E4 | Labels | Local measurements without models are **real (local, no model)**. Downstream task success is **unverified** in P10 unless a real-run comparison is approved and recorded |

## Amendment after implementation and the independent review (2026-12-18)
| # | Change |
|---|---|
| T7 | The request view is always built from the tree **recomputed** from the snapshot's catalog metadata; the stored tables only have to match it exactly (nodes, labels, ids, edges, memberships, digest), else `unavailable`. A forged but internally valid stored tree can no longer place sources under forbidden labels. Callers get a generic "missing or invalid" reason; details go to `rebuild()` only. Cost: O(sources) per request (`ponytail:`) |
| T8 | Splits are alphabetical ranges of labels/titles, not semantic clusters (`ponytail:`); a source belongs to exactly one node (no aliases). Incremental updates rebuild the whole revision tree (metadata only) |
| T9 | Status: the visit limit is `min(budget.max_nodes, max_visited)` across all beam attempts; a search cut by width, visits or depth and not rescued by the global fallback is `partial`, also with zero hits |
| T10 | A reranker is `(id, callable)` with a stable id (`name@1`) that is part of `index_version` |
| T11 | New opt-in `fallback_on: uncovered` (default `empty`): a global lexical pass also runs when a query term matched no source on the beam, and its new sources are merged; the mode is part of `index_version` |
| T12 | Bridge: on fallback to File, destinations are the requested provider's ∩ the actual provider's; the tree module is imported lazily so a File-only setup never depends on it |
| T13 | After an independent review: any branch left out of the beam (also one whose descriptor did not match) makes the result `partial` unless the complete global pass ran, since descriptors hold only titles, headings and top keywords. The tree's sort key carries a node/source tag and tolerates legacy non-string titles, so no single (possibly forbidden) source can make the tree unavailable for every caller |
| E5 | Result (`docs/benchmarks/p10/`): the tree does not beat File on these corpora (lower recall with default settings, about 2× latency; with `uncovered`, equal recall on the fixture and at 1000/10000 but 0.952 at 100: when the beam finds a source matching every term, no global pass runs, so a duplicate stored under another branch is missed). **File stays the default**; M2's "improvement" goal is not met and is reported as such. Next levers if it is revisited: semantic splits (Hydrogen classification), aliases, queries without unique key terms, and a downstream comparison |
