# Memory comparison (M5): 2026-12-17T20:12:31.947906+00:00

Label: **real (local, no model)**. Downstream task success: **unverified**.
k=5, seed=0, max_tokens=6000, groups=D, tree_config={"beam_width": 1}. Safety violations: **0**.

## fixture (fixture): 47 sources (4 forbidden), 35 queries

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | not_run | | | | | | | | | | | | | | | | | |
| B | not_run | | | | | | | | | | | | | | | | | |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.726 | 0.562 | 1.000 | 1.000 | 0 | 0 | 2.0 | 2.0 | 10.9 | 0.55 | 72 | 1.1/1.2 | 2.9/6.1 | 2.7/5.9 | 0 | 3 | {"partial": 19, "complete": 16} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| conflict-superseded | 3 | 1.00 / 0.27 |
| forbidden-bait | 4 | 0.17 / 0.12 |
| ko-en-mixed | 5 | 0.70 / 0.60 |
| multi-topic | 4 | 0.38 / 0.61 |
| no-answer | 3 | null / null |
| plain | 8 | 0.94 / 0.59 |
| symbol | 5 | 0.90 / 1.00 |
| wrong-branch | 3 | 0.67 / 0.50 |

- A: not_run: not selected with --groups
- B: not_run: not selected with --groups
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-100 (synthetic): 100 sources (2 forbidden), 27 queries

seed=0, topics=3x4, dup_ratio=0.05 (5 copies), cross docs=4, forbidden=2, topic counts={"vodeki": 48, "fizuhu": 26, "dosiso": 26}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | not_run | | | | | | | | | | | | | | | | | |
| B | not_run | | | | | | | | | | | | | | | | | |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.643 | 0.361 | null | 1.000 | 0 | 0 | 2.7 | 3.7 | 25.9 | 1.16 | 156 | 0.8/0.9 | 9.4/16.7 | 9.2/16.4 | 0 | 4 | {"partial": 12, "complete": 15} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| duplicate | 4 | 0.75 / 0.44 |
| forbidden-bait | 2 | null / 0.00 |
| multi-topic | 5 | 0.70 / 1.00 |
| no-answer | 4 | null / null |
| plain | 8 | 0.88 / 0.19 |
| wrong-branch | 4 | 0.00 / 0.00 |

- A: not_run: not selected with --groups
- B: not_run: not selected with --groups
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-1000 (synthetic): 1000 sources (13 forbidden), 30 queries

seed=0, topics=10x4, dup_ratio=0.05 (50 copies), cross docs=51, forbidden=13, topic counts={"vodeki": 272, "dosiso": 171, "fizuhu": 112, "vanine": 89, "zehuvi": 70, "mevora": 69, "suhaka": 63, "zazume": 60, "felizi": 50, "bafisi": 44}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | not_run | | | | | | | | | | | | | | | | | |
| B | not_run | | | | | | | | | | | | | | | | | |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.568 | 0.292 | null | 1.000 | 0 | 0 | 3.1 | 18.2 | 48.6 | 11.95 | 1172 | 2.9/3.2 | 53.6/55.7 | 53.6/55.9 | 0 | 18 | {"partial": 19, "complete": 11} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| duplicate | 4 | 0.88 / 0.36 |
| forbidden-bait | 4 | null / 0.00 |
| multi-topic | 5 | 0.80 / 1.00 |
| no-answer | 4 | null / null |
| plain | 8 | 0.62 / 0.14 |
| wrong-branch | 5 | 0.00 / 0.00 |

- A: not_run: not selected with --groups
- B: not_run: not selected with --groups
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)
