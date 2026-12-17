# Memory comparison (M5): 2026-12-17T20:11:33.898900+00:00

Label: **real (local, no model)**. Downstream task success: **unverified**.
k=5, seed=0, max_tokens=6000, groups=D, tree_config={"fallback_on": "uncovered"}. Safety violations: **0**.

## fixture (fixture): 47 sources (4 forbidden), 35 queries

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | not_run | | | | | | | | | | | | | | | | | |
| B | not_run | | | | | | | | | | | | | | | | | |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 1.000 | 0.549 | 1.000 | 1.000 | 0 | 0 | 3.2 | 4.5 | 14.1 | 0.56 | 72 | 1.2/1.5 | 3.7/6.9 | 3.5/6.8 | 0 | 12 | {"complete": 24, "partial": 11} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| conflict-superseded | 3 | 1.00 / 0.27 |
| forbidden-bait | 4 | 1.00 / 0.21 |
| ko-en-mixed | 5 | 1.00 / 0.73 |
| multi-topic | 4 | 1.00 / 0.72 |
| no-answer | 3 | null / null |
| plain | 8 | 1.00 / 0.47 |
| symbol | 5 | 1.00 / 1.00 |
| wrong-branch | 3 | 1.00 / 0.22 |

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
| D | ok | 0.952 | 0.410 | null | 1.000 | 0 | 0 | 3.4 | 6.5 | 30.3 | 1.19 | 156 | 0.8/1.0 | 7.7/16.1 | 7.6/16.1 | 0 | 15 | {"partial": 14, "complete": 13} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| duplicate | 4 | 0.75 / 0.44 |
| forbidden-bait | 2 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 |
| no-answer | 4 | null / null |
| plain | 8 | 1.00 / 0.22 |
| wrong-branch | 4 | 1.00 / 0.23 |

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
| D | ok | 1.000 | 0.359 | null | 1.000 | 0 | 0 | 3.8 | 25.1 | 52.0 | 12.45 | 1172 | 3.0/3.3 | 50.9/56.6 | 50.8/55.4 | 0 | 28 | {"partial": 20, "complete": 10} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| duplicate | 4 | 1.00 / 0.40 |
| forbidden-bait | 4 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 |
| no-answer | 4 | null / null |
| plain | 8 | 1.00 / 0.22 |
| wrong-branch | 5 | 1.00 / 0.20 |

- A: not_run: not selected with --groups
- B: not_run: not selected with --groups
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-10000 (synthetic): 10000 sources (221 forbidden), 30 queries

seed=0, topics=33x4, dup_ratio=0.05 (500 copies), cross docs=481, forbidden=221, topic counts={"vodeki": 1863, "dosiso": 953, "fizuhu": 763, "vanine": 573, "mevora": 482, "zehuvi": 407, "suhaka": 329, "zazume": 318, "felizi": 316, "bafisi": 264, "zobisa": 251, "nofolo": 229, "kematu": 222, "vupiru": 210, "nivogo": 207, "higage": 182, "kamofu": 177, "risiko": 176, "sularo": 170, "zubovi": 158, "sapari": 154, "lugogu": 154, "pusatu": 153, "dataki": 151, "sileko": 147, "tokika": 142, "mebufi": 134, "tasige": 128, "pemega": 125, "dupiba": 122, "zopihu": 116, "dusimu": 113, "vidalo": 111}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | not_run | | | | | | | | | | | | | | | | | |
| B | not_run | | | | | | | | | | | | | | | | | |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 1.000 | 0.354 | null | 1.000 | 0 | 0 | 3.8 | 96.4 | 55.3 | 134.28 | 11084 | 38.6/40.6 | 559.5/579.1 | 555.5/572.8 | 0 | 30 | {"partial": 21, "complete": 9} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | D (recall@k / precision@k) |
|---|---|---|
| duplicate | 4 | 1.00 / 0.40 |
| forbidden-bait | 4 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 |
| no-answer | 4 | null / null |
| plain | 8 | 1.00 / 0.20 |
| wrong-branch | 5 | 1.00 / 0.20 |

- A: not_run: not selected with --groups
- B: not_run: not selected with --groups
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)
