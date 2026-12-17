"""P10 M5 memory comparison harness (offline, no models; ADR-0012 E1-E4).

Usage: python scripts/p10/memory_bench.py [--scales 100,1000] [--groups A,B,D] [--seed 0] [--k 5]
                                          [--no-fixture] [--tree-config JSON] [--out DIR]
Default: the hand-labelled fixture plus synthetic corpora at N=100 and N=1000 (ask for 10000 explicitly).
Writes DIR/results.json (raw per-query results + aggregates) and DIR/summary.md.
Exits 1 if any group returned a ref matching no permitted record (safety violation), 2 on bad arguments.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from semantic_memory.bench import fixture, run, synthetic, write_report
from semantic_memory.bench.runner import DEFAULT_MAX_TOKENS, GROUPS


def main(argv=None, provider_classes=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scales", default="100,1000", help="synthetic sizes, comma-separated ('' for none)")
    ap.add_argument("--groups", default="A,B,D")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    ap.add_argument("--no-fixture", action="store_true")
    ap.add_argument("--tree-config", default=None, help="JSON object passed to the tree provider as tree=")
    ap.add_argument("--out", default=None, help="output directory (default: a new temp dir)")
    a = ap.parse_args(argv)
    try:
        scales = [int(s) for s in a.scales.split(",") if s.strip()]
        groups = tuple(g.strip().upper() for g in a.groups.split(",") if g.strip())
        tree = json.loads(a.tree_config) if a.tree_config else None
    except ValueError as e:
        ap.error(str(e))
    if not set(groups) <= set(GROUPS) or a.k < 1 or (tree is not None and not isinstance(tree, dict)):
        ap.error("groups must be among A,B,C,D,E; k >= 1; --tree-config must be a JSON object")
    out = Path(a.out) if a.out else Path(tempfile.mkdtemp(prefix="memory-bench-"))
    datasets = ([] if a.no_fixture else [fixture()]) + [synthetic(n, a.seed) for n in scales]
    with tempfile.TemporaryDirectory(prefix="memory-bench-work-") as work:
        report = run(datasets, groups, k=a.k, work_dir=Path(work), seed=a.seed, tree_config=tree,
                     provider_classes=provider_classes, max_tokens=a.max_tokens)
    jp, mp = write_report(report, out)
    print(f"results: {jp}\nsummary: {mp}\nlabel: {report['label']}; safety violations: {report['safety_violations']}")
    for d in report["datasets"]:
        for g, r in d["groups"].items():
            if "aggregate" in r:
                al = r["aggregate"]["all"]
                print(f"  {d['name']:<16} {g}: recall={al['recall']['value']} precision={al['precision']['value']} "
                      f"unauthorized={al['unauthorized_returned']} failed={al['failed_count']}")
            else:
                print(f"  {d['name']:<16} {g}: {r['status']}")
    return 1 if report["safety_violations"] else 0


if __name__ == "__main__":
    sys.exit(main())
