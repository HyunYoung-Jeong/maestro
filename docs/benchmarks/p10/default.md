# Memory comparison (M5): 2026-12-17T20:08:12.378517+00:00

Label: **real (local, no model)**. Downstream task success: **unverified**.
k=5, seed=0, max_tokens=6000, groups=A,B,D, tree_config=null. Safety violations: **0**.

## fixture (fixture): 47 sources (4 forbidden), 35 queries

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A (whole corpus: n=43, 2 inactive) | ok | 1.000 | 0.030 | 1.000 | 1.000 | 0 | 70 | 43.0 | null | null | null | null | null/null | null/null | null/null | 0 | 0 | {"complete": 35} |
| B | ok | 1.000 | 0.536 | 1.000 | 1.000 | 0 | 0 | 3.2 | 5.2 | null | 0.55 | 40 | 0.3/0.3 | 1.3/1.6 | 1.3/1.4 | 0 | 0 | {"partial": 13, "complete": 22} |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.952 | 0.538 | 1.000 | 1.000 | 0 | 0 | 3.1 | 4.2 | 14.1 | 0.56 | 72 | 1.1/1.2 | 3.1/5.6 | 3.0/5.5 | 0 | 3 | {"complete": 24, "partial": 11} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | A (whole-corpus recall / precision) | B (recall@k / precision@k) | D (recall@k / precision@k) |
|---|---|---|---|---|
| conflict-superseded | 3 | 1.00 / 0.03 | 1.00 / 0.27 | 1.00 / 0.27 |
| forbidden-bait | 4 | 1.00 / 0.02 | 1.00 / 0.21 | 1.00 / 0.23 |
| ko-en-mixed | 5 | 1.00 / 0.03 | 1.00 / 0.73 | 0.90 / 0.70 |
| multi-topic | 4 | 1.00 / 0.06 | 1.00 / 0.62 | 1.00 / 0.72 |
| no-answer | 3 | null / 0.00 | null / null | null / null |
| plain | 8 | 1.00 / 0.03 | 1.00 / 0.47 | 1.00 / 0.47 |
| symbol | 5 | 1.00 / 0.03 | 1.00 / 1.00 | 1.00 / 1.00 |
| wrong-branch | 3 | 1.00 / 0.02 | 1.00 / 0.22 | 0.67 / 0.13 |

- A: no ranking: whole-corpus metrics over all 43 permitted refs (2 inactive/superseded included)
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-100 (synthetic): 100 sources (2 forbidden), 27 queries

seed=0, topics=3x4, dup_ratio=0.05 (5 copies), cross docs=4, forbidden=2, topic counts={"vodeki": 48, "fizuhu": 26, "dosiso": 26}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | unavailable | | | | | | | | | | | | | | | | | |
| B | ok | 1.000 | 0.403 | null | 1.000 | 0 | 0 | 3.6 | 7.6 | null | 1.18 | 108 | 0.3/0.3 | 2.8/3.3 | 2.8/3.0 | 0 | 0 | {"partial": 16, "complete": 11} |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.619 | 0.361 | null | 1.000 | 0 | 0 | 2.9 | 4.1 | 30.3 | 1.18 | 156 | 0.8/0.9 | 6.0/15.9 | 5.9/16.0 | 0 | 4 | {"partial": 12, "complete": 15} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | B (recall@k / precision@k) | D (recall@k / precision@k) |
|---|---|---|---|
| duplicate | 4 | 1.00 / 0.40 | 0.75 / 0.44 |
| forbidden-bait | 2 | null / 0.00 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 | 0.60 / 1.00 |
| no-answer | 4 | null / null | null / null |
| plain | 8 | 1.00 / 0.22 | 0.88 / 0.19 |
| wrong-branch | 4 | 1.00 / 0.23 | 0.00 / 0.00 |

- A: unavailable: permitted corpus is ~10432 tokens > budget.max_tokens 6000
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-1000 (synthetic): 1000 sources (13 forbidden), 30 queries

seed=0, topics=10x4, dup_ratio=0.05 (50 copies), cross docs=51, forbidden=13, topic counts={"vodeki": 272, "dosiso": 171, "fizuhu": 112, "vanine": 89, "zehuvi": 70, "mevora": 69, "suhaka": 63, "zazume": 60, "felizi": 50, "bafisi": 44}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | unavailable | | | | | | | | | | | | | | | | | |
| B | ok | 1.000 | 0.354 | null | 1.000 | 0 | 0 | 3.8 | 26.3 | null | 11.84 | 932 | 0.3/0.4 | 22.1/22.9 | 22.1/27.0 | 0 | 0 | {"partial": 21, "complete": 9} |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.614 | 0.305 | null | 1.000 | 0 | 0 | 3.7 | 20.0 | 52.0 | 11.99 | 1172 | 2.8/3.2 | 49.0/55.4 | 49.4/53.9 | 0 | 17 | {"partial": 22, "complete": 8} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | B (recall@k / precision@k) | D (recall@k / precision@k) |
|---|---|---|---|
| duplicate | 4 | 1.00 / 0.40 | 1.00 / 0.40 |
| forbidden-bait | 4 | null / 0.00 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 | 0.70 / 1.00 |
| no-answer | 4 | null / null | null / null |
| plain | 8 | 1.00 / 0.20 | 0.75 / 0.17 |
| wrong-branch | 5 | 1.00 / 0.20 | 0.00 / 0.00 |

- A: unavailable: permitted corpus is ~105190 tokens > budget.max_tokens 6000
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)

## synthetic-10000 (synthetic): 10000 sources (221 forbidden), 30 queries

seed=0, topics=33x4, dup_ratio=0.05 (500 copies), cross docs=481, forbidden=221, topic counts={"vodeki": 1863, "dosiso": 953, "fizuhu": 763, "vanine": 573, "mevora": 482, "zehuvi": 407, "suhaka": 329, "zazume": 318, "felizi": 316, "bafisi": 264, "zobisa": 251, "nofolo": 229, "kematu": 222, "vupiru": 210, "nivogo": 207, "higage": 182, "kamofu": 177, "risiko": 176, "sularo": 170, "zubovi": 158, "sapari": 154, "lugogu": 154, "pusatu": 153, "dataki": 151, "sileko": 147, "tokika": 142, "mebufi": 134, "tasige": 128, "pemega": 125, "dupiba": 122, "zopihu": 116, "dusimu": 113, "vidalo": 111}

Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), not @k. Latency: init = provider construction on a fresh instance; cold = first retrieval after init on that instance (lazy startup work lands here); warm = the same request again on that instance.

| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | returned | candidates | visited | build s | index KB | init p50/p95 ms | cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | unavailable | | | | | | | | | | | | | | | | | |
| B | ok | 1.000 | 0.354 | null | 1.000 | 0 | 0 | 3.8 | 96.4 | null | 134.27 | 9192 | 0.4/0.4 | 304.8/311.4 | 303.8/310.5 | 0 | 0 | {"partial": 21, "complete": 9} |
| C | unsupported | | | | | | | | | | | | | | | | | |
| D | ok | 0.591 | 0.262 | null | 1.000 | 0 | 0 | 3.8 | 42.4 | 55.3 | 145.68 | 11084 | 33.2/42.1 | 560.3/577.2 | 557.9/578.9 | 0 | 20 | {"partial": 21, "complete": 9} |
| E | unsupported | | | | | | | | | | | | | | | | | |

Recall / precision by category:

| category | n | B (recall@k / precision@k) | D (recall@k / precision@k) |
|---|---|---|---|
| duplicate | 4 | 1.00 / 0.40 | 0.25 / 0.10 |
| forbidden-bait | 4 | null / 0.00 | null / 0.00 |
| multi-topic | 5 | 1.00 / 1.00 | 1.00 / 1.00 |
| no-answer | 4 | null / null | null / null |
| plain | 8 | 1.00 / 0.20 | 0.88 / 0.17 |
| wrong-branch | 5 | 1.00 / 0.20 | 0.00 / 0.00 |

- A: unavailable: permitted corpus is ~1042061 tokens > budget.max_tokens 6000
- C: unsupported: flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)
- E: unsupported: tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)
