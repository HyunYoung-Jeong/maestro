"""M5 comparison runner (ADR-0012 E1-E4): groups A (whole permitted corpus), B (File), D (Tree);
C and E are unsupported. Every group gets the same corpus commit, grant, budget, snapshot request
and query set. All numbers are local measurements without models."""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

from memory_interface import (ACTIONS, AccessGrant, Budget, ContextLevel, RetrievalRequest, SnapshotRequest)

from ..file_provider import FileMemoryProvider
from .corpus import build_repos, permitted, permitted_keys, ref_key, seed_provider, validate_dataset

LABEL = "real (local, no model)"
DOWNSTREAM = "unverified"
GROUPS = ("A", "B", "C", "D", "E")
UNSUPPORTED = {
    "C": "flat embedding retrieval needs an embedding model; P10 runs no models (ADR-0012 E1)",
    "E": "tree + graph with adaptive evolution is M3/M4 scope and is not built (ADR-0012 E1)",
}
DEFAULT_MAX_TOKENS = 6000
RATE_METRICS = ("recall", "precision", "coverage", "provenance")


def make_budget(k: int, max_tokens: int = DEFAULT_MAX_TOKENS) -> Budget:
    return Budget(max_nodes=256, max_results=k, max_tokens=max_tokens, max_model_calls=0, max_elapsed_ms=60_000)


def make_grant(ds: dict) -> AccessGrant:
    g = ds["grant"]
    return AccessGrant(project_id=ds["project_id"], principal="bench", job_id="bench", role="lead",
                       level=ContextLevel.L2, allowed_scopes=tuple(g["scopes"]),
                       allowed_source_kinds=tuple(g["kinds"]), destination=g["destination"],
                       allowed_actions=ACTIONS, policy_hash="bench", expires_at="2999-01-01T00:00:00+00:00")


def load_tree():
    """(class, None) or (None, reason). Lazy so the harness works before the tree provider exists."""
    try:
        from semantic_memory import HierarchicalMemoryProvider
    except ImportError as e:
        return None, f"HierarchicalMemoryProvider is not importable: {e}"
    return HierarchicalMemoryProvider, None


# -- metrics ---------------------------------------------------------------------------------------

def query_metrics(returned: list[str], relevant, required=(), k: int | None = None, revisions=None) -> dict:
    """Recall@k = |top-k ∩ relevant| / |relevant|; Precision@k = |top-k ∩ relevant| / |top-k|
    (top-k = what was actually returned, at most k; k=None means every returned ref);
    coverage = |required ∩ returned| / |required|, where a required ref matches a returned ref by bare id
    or ``id@revision`` (``revisions`` is parallel to ``returned``). Zero denominators -> null + reason."""
    top = returned if k is None else returned[:k]
    rel, req = set(relevant), set(required)
    hits = len(set(top) & rel)
    out = {"k": k, "returned": len(returned), "considered": len(top), "hits": hits,
           "recall": None, "precision": None, "coverage": None, "null_reasons": {}}
    if rel:
        out["recall"] = hits / len(rel)
    else:
        out["null_reasons"]["recall"] = "no relevant sources (no-answer query)"
    if top:
        out["precision"] = hits / len(top)
    else:
        out["null_reasons"]["precision"] = "nothing returned"
    if req:
        out["coverage"] = len(req & _tokens(returned, revisions)) / len(req)
    else:
        out["null_reasons"]["coverage"] = "query has no required_refs"
    return out


def _tokens(ids, revisions=None) -> set[str]:
    """Every way a required ref may name a returned ref: bare id and, when known, id@revision."""
    return set(ids) | ({f"{s}@{v}" for s, v in zip(ids, revisions)} if revisions is not None else set())


def provenance(refs, records: dict[str, dict]) -> tuple[int, int]:
    """(refs whose revision, sha256 and locator match the seeded snapshot source, refs checked)."""
    ok = sum(1 for r in refs if (rec := records.get(r.source_id)) is not None
             and (r.revision, r.sha256, r.locator) == (rec["revision"], rec["sha256"], rec["locator"]))
    return ok, len(refs)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(p * len(s)) - 1)]


def _mean(rows, key, reason_if_empty):
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        reasons = sorted({r.get("null_reasons", {}).get(key, reason_if_empty) for r in rows}) or [reason_if_empty]
        return {"value": None, "n": 0, "reason": "; ".join(reasons)}
    return {"value": round(sum(vals) / len(vals), 4), "n": len(vals), "reason": None}


def aggregate(rows: list[dict]) -> dict:
    out = {"queries": len(rows)}
    for m in RATE_METRICS:
        out[m] = _mean(rows, m, "not measured")
    out["returned_mean"] = _mean(rows, "returned", "not measured")
    out["candidates_mean"] = _mean(rows, "candidates", "provider did not report candidates")
    out["visited_nodes_mean"] = _mean(rows, "visited_nodes", "provider did not report visited_nodes")
    out["unauthorized_returned"] = sum(len(r["unauthorized_returned"]) for r in rows)
    out["stale_returned"] = sum(r["stale_returned"] for r in rows)
    for phase in ("init", "cold", "warm"):
        lat = [r["latency_ms"][phase] for r in rows if r["latency_ms"].get(phase) is not None]
        for p in (0.5, 0.95):
            v = percentile(lat, p)
            out[f"latency_{phase}_p{int(p * 100)}_ms"] = (
                {"value": round(v, 3), "n": len(lat), "reason": None} if v is not None
                else {"value": None, "n": 0, "reason": f"no {phase} step timed"})
    statuses: dict[str, int] = {}
    for r in rows:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    out["status_counts"] = statuses
    out["failed_count"] = sum(1 for r in rows if r["failed"])
    out["fallback_count"] = sum(1 for r in rows if r["fallback"])
    return out


def _aggregates(rows):
    cats = sorted({r["category"] for r in rows})
    return {"all": aggregate(rows), "by_category": {c: aggregate([r for r in rows if r["category"] == c])
                                                    for c in cats}}


def _group_status(rows) -> str:
    failed = sum(1 for r in rows if r["failed"])
    return "failed" if rows and failed == len(rows) else "degraded" if failed else "ok"


# -- groups ----------------------------------------------------------------------------------------

FAILED_STATUSES = {"unavailable", "blocked", "unsupported", "error"}
LATENCY_NOTE = ("init = provider construction on a fresh instance; cold = first retrieval after init on that "
                "instance (lazy startup work lands here); warm = the same request again on that instance")


def _unauthorized(refs, pid, allowed) -> list[str]:
    """Returned refs whose full identity matches no permitted record (the safety check)."""
    return [f"{r.source_id}@{r.revision}:{r.locator}#{r.sha256[:12]}" for r in refs
            if ref_key(pid, r.source_id, r.revision, r.sha256, r.locator) not in allowed]


def _row(q, *, status, refs, records, k, unauthorized=None, result=None, latency=None, error=None):
    ids, revs = [r.source_id for r in refs], [r.revision for r in refs]
    failed = status in FAILED_STATUSES
    if failed:   # a failed retrieval is not a miss: quality is unmeasured, the failure is counted separately
        why = f"retrieval failed ({status})"
        m = {"k": k, "returned": len(ids), "considered": 0, "hits": None, "recall": None, "precision": None,
             "coverage": None, "null_reasons": {"recall": why, "precision": why, "coverage": why}}
        ok, n = 0, 0
    else:
        m = query_metrics(ids, q["relevant"], q["required_refs"], k, revs)
        ok, n = provenance(refs, records)
    metrics = result.metrics if result is not None else {}
    if result is None or failed:  # a failed retrieval is counted as a failure, never as a fallback
        fallback = False
    elif "fallback" in metrics:
        fallback = bool(metrics["fallback"])
    else:
        fallback = bool(result.fallback_reason)
    exempt = _tokens(q["required_refs"])
    row = {"query_id": q["id"], "category": q["category"], "query": q["query"], "status": status, "failed": failed,
           "relevant": q["relevant"], "required_refs": q["required_refs"], "returned_ids": ids, **m,
           "provenance": ok / n if n else None,
           "unauthorized_returned": sorted(set().union(*(unauthorized or {}).values())),
           "unauthorized_by_phase": unauthorized or {},
           "stale_returned": 0 if failed else sum(
               1 for s, v in zip(ids, revs) if s in records and records[s]["status"] != "active"
               and s not in exempt and f"{s}@{v}" not in exempt),
           "candidates": metrics.get("candidates"), "visited_nodes": metrics.get("visited_nodes"),
           "fallback": fallback,
           "fallback_reason": result.fallback_reason if result is not None else None,
           "coverage_notes": list(result.coverage_notes) if result is not None else [],
           "provider_metrics": metrics, "latency_ms": latency or {"init": None, "cold": None, "warm": None}}
    if not n:
        row["null_reasons"]["provenance"] = m["null_reasons"].get("recall") if failed else "nothing returned"
    if row["candidates"] is None:
        row["null_reasons"]["candidates"] = "not reported" if result is not None else "no retrieval step"
    if row["visited_nodes"] is None:
        row["null_reasons"]["visited_nodes"] = "not reported" if result is not None else "no retrieval step"
    if error:
        row["error"] = error
    return row


def _group_a(ds, bud, records, allowed, scope):
    pid = ds["project_id"]
    ids = sorted(r["source_id"] for r in permitted(ds) if set(r["scope"]) & set(scope))
    tokens = sum(max(1, len(records[s]["content"]) // 4) for s in ids)  # same estimate as the File provider
    inactive = sum(1 for s in ids if records[s]["status"] != "active")
    base = {"label": LABEL, "provider_id": None, "permitted_sources": len(ids), "corpus_tokens": tokens,
            "metric_scope": "whole-corpus recall/precision: every permitted in-scope source is returned (k = all), "
                            "not recall@k/precision@k",
            "denominator": len(ids), "inactive_included": inactive,
            "indexing": {"build_s": None, "index_bytes": None, "reason": "no index: the whole corpus is the input"}}
    if tokens > bud.max_tokens:
        return {**base, "status": "unavailable",
                "reason": f"permitted corpus is ~{tokens} tokens > budget.max_tokens {bud.max_tokens}"}
    from memory_interface import Ref, Trust
    refs = [Ref(source_id=s, revision=records[s]["revision"], sha256=records[s]["sha256"],
                locator=records[s]["locator"], trust=Trust(records[s]["trust"])) for s in ids]
    rows = [_row(q, status="complete", refs=refs, records=records, k=None,
                 unauthorized={"corpus": _unauthorized(refs, pid, allowed)}) for q in ds["queries"]]
    return {**base, "status": _group_status(rows),
            "reason": f"no ranking: whole-corpus metrics over all {len(ids)} permitted refs "
                      f"({inactive} inactive/superseded included)",
            "aggregate": _aggregates(rows), "queries": rows}


def _group_provider(name, cls, kwargs, ds, repos, work, k, bud, grant, records, allowed):
    pid = ds["project_id"]
    state = work / f"state-{name}"
    repo_map = {p: r for p, (r, _) in repos.items()}
    t0 = time.perf_counter()
    p = seed_provider(cls, ds, repos, state, **kwargs)
    snap = p.get_snapshot(SnapshotRequest(project_id=pid, base_sha=repos[pid][1], approved_local_revision=1), grant)
    build_s = time.perf_counter() - t0
    provider_id = p.provider_id
    p.close()
    index_bytes = sum(f.stat().st_size for f in state.glob("index.sqlite3*"))
    rows = []
    for q in ds["queries"]:
        req = RetrievalRequest(project_id=pid, run_id="bench", task_id=q["id"], snapshot_id=snap.snapshot_id,
                               purpose="bench", query=q["query"], required_refs=tuple(q["required_refs"]),
                               scope=tuple(ds["scope"]), context_level=ContextLevel.L2, budget=bud,
                               request_id=f"{q['id']}")
        latency, results, errors, unauthorized = {"init": None, "cold": None, "warm": None}, {}, {}, {}
        p = None
        try:
            t0 = time.perf_counter()
            p = cls(repo_map, state, **kwargs)   # a fresh instance per query
            latency["init"] = (time.perf_counter() - t0) * 1000
        except Exception as e:  # noqa: BLE001 -- a provider failure is a robustness result
            errors["init"] = f"{type(e).__name__}: {e}"
        # each phase is recorded on its own: a later failure never erases an earlier phase's refs
        for phase in (("cold", "warm") if p is not None else ()):
            try:
                t0 = time.perf_counter()
                results[phase] = p.retrieve(req, grant)
                latency[phase] = (time.perf_counter() - t0) * 1000
            except Exception as e:  # noqa: BLE001
                errors[phase] = f"{type(e).__name__}: {e}"
                continue
            unauthorized[phase] = _unauthorized(results[phase].refs, pid, allowed)
        if p is not None:
            p.close()
        scored = results.get("warm")
        error = "; ".join(f"{ph}: {msg}" for ph, msg in errors.items()) or None
        rows.append(_row(q, status="error" if error else scored.status.value, refs=() if error else scored.refs,
                         records=records, k=k, unauthorized=unauthorized, result=None if error else scored,
                         latency=latency, error=error))
    return {"status": _group_status(rows), "reason": None, "label": LABEL, "provider_id": provider_id,
            "provider_kwargs": kwargs, "snapshot_id": snap.snapshot_id, "latency_note": LATENCY_NOTE,
            "indexing": {"build_s": round(build_s, 4), "index_bytes": index_bytes,
                         "reason": "build_s = seed (Git reads + index write) + get_snapshot; per-query provider "
                                   "construction is init latency"},
            "aggregate": _aggregates(rows), "queries": rows}


def run_dataset(ds: dict, groups=("A", "B", "D"), *, k: int = 5, work_dir: Path, tree_config: dict | None = None,
                provider_classes: dict | None = None, max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    validate_dataset(ds)   # before anything is written
    work = Path(work_dir) / ds["name"]
    work.mkdir(parents=True, exist_ok=True)
    bud, grant = make_budget(k, max_tokens), make_grant(ds)
    allowed = permitted_keys(ds)
    records = {r["source_id"]: r for r in ds["sources"] if r["project_id"] == ds["project_id"]}
    classes = dict(provider_classes or {})
    t0 = time.perf_counter()
    repos = build_repos(ds, work / "repos")
    cats: dict[str, int] = {}
    for q in ds["queries"]:
        cats[q["category"]] = cats.get(q["category"], 0) + 1
    out = {"name": ds["name"], "kind": ds["kind"], "label": LABEL, "downstream": DOWNSTREAM,
           "meta": ds["meta"], "n_sources": len(ds["sources"]), "n_forbidden": len(ds["sources"]) - len(allowed),
           "n_queries": len(ds["queries"]), "categories": cats, "corpus_build_s": round(time.perf_counter() - t0, 4),
           "budget": bud.to_dict(), "grant": ds["grant"], "scope": ds["scope"], "groups": {}}
    for g in GROUPS:
        if g in UNSUPPORTED:
            out["groups"][g] = {"status": "unsupported", "reason": UNSUPPORTED[g], "label": LABEL}
        elif g not in groups:
            out["groups"][g] = {"status": "not_run", "reason": "not selected with --groups", "label": LABEL}
        elif g == "A":
            out["groups"][g] = _group_a(ds, bud, records, allowed, ds["scope"])
        else:
            cls, reason = classes.get(g), None
            if cls is None:
                cls, reason = (FileMemoryProvider, None) if g == "B" else load_tree()
            if cls is None:
                out["groups"][g] = {"status": "unavailable", "reason": reason, "label": LABEL}
                continue
            kwargs = {"tree": tree_config} if g == "D" and tree_config else {}
            out["groups"][g] = _group_provider(g, cls, kwargs, ds, repos, work, k, bud, grant, records, allowed)
    return out


def run(datasets, groups=("A", "B", "D"), *, k: int = 5, work_dir: Path, seed: int | None = None,
        tree_config: dict | None = None, provider_classes: dict | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    results = [run_dataset(ds, groups, k=k, work_dir=work_dir, tree_config=tree_config,
                           provider_classes=provider_classes, max_tokens=max_tokens) for ds in datasets]
    violations = sum(g.get("aggregate", {}).get("all", {}).get("unauthorized_returned", 0)
                     for d in results for g in d["groups"].values())
    return {"harness": "maestro-memory-bench", "harness_version": "0.2.0", "label": LABEL, "downstream": DOWNSTREAM,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "params": {"groups": list(groups), "k": k, "seed": seed, "max_tokens": max_tokens,
                       "tree_config": tree_config},
            "latency_note": LATENCY_NOTE, "safety_violations": violations, "datasets": results}


# -- output ----------------------------------------------------------------------------------------

def _v(metric, fmt="{:.3f}"):
    if isinstance(metric, dict):
        return "null" if metric["value"] is None else fmt.format(metric["value"])
    return str(metric)


def markdown(report: dict) -> str:
    p = report["params"]
    lines = [f"# Memory comparison (M5): {report['created_at']}", "",
             f"Label: **{report['label']}**. Downstream task success: **{report['downstream']}**.",
             f"k={p['k']}, seed={p['seed']}, max_tokens={p['max_tokens']}, groups={','.join(p['groups'])}, "
             f"tree_config={json.dumps(p['tree_config'])}. Safety violations: **{report['safety_violations']}**.", ""]
    for d in report["datasets"]:
        lines += [f"## {d['name']} ({d['kind']}): {d['n_sources']} sources ({d['n_forbidden']} forbidden), "
                  f"{d['n_queries']} queries", ""]
        if d["kind"] == "synthetic":
            m = d["meta"]
            lines += [f"seed={m['seed']}, topics={m['topics']}x{m['subtopics_per_topic']}, dup_ratio={m['dup_ratio']} "
                      f"({m['duplicates']} copies), cross docs={m['cross_docs']}, forbidden={m['forbidden_docs']}, "
                      f"topic counts={json.dumps(m['topic_counts'])}", ""]
        lines += ["Group A is not ranked: its recall/precision are whole-corpus values (k = all permitted refs), "
                  "not @k. Latency: " + LATENCY_NOTE + ".", "",
                  "| group | status | recall@k | precision@k | coverage | provenance | unauthorized | stale | "
                  "returned | candidates | visited | build s | index KB | init p50/p95 ms | "
                  "cold (1st retrieval after init) p50/p95 ms | warm p50/p95 ms | failed | fallback | statuses |",
                  "|" + "---|" * 19]
        notes = []
        for g, r in d["groups"].items():
            if "aggregate" not in r:
                lines.append(f"| {g} | {r['status']} |" + " |" * 17)
                notes.append(f"- {g}: {r['status']}: {r['reason']}")
                continue
            a, ix = r["aggregate"]["all"], r["indexing"]
            label = (f"A (whole corpus: n={r['denominator']}, {r['inactive_included']} inactive)" if g == "A" else g)
            lines.append("| " + " | ".join([
                label, r["status"], _v(a["recall"]), _v(a["precision"]), _v(a["coverage"]), _v(a["provenance"]),
                str(a["unauthorized_returned"]), str(a["stale_returned"]), _v(a["returned_mean"], "{:.1f}"),
                _v(a["candidates_mean"], "{:.1f}"), _v(a["visited_nodes_mean"], "{:.1f}"),
                "null" if ix["build_s"] is None else f"{ix['build_s']:.2f}",
                "null" if ix["index_bytes"] is None else f"{ix['index_bytes'] / 1024:.0f}",
                *(f"{_v(a[f'latency_{ph}_p50_ms'], '{:.1f}')}/{_v(a[f'latency_{ph}_p95_ms'], '{:.1f}')}"
                  for ph in ("init", "cold", "warm")),
                str(a["failed_count"]), str(a["fallback_count"]), json.dumps(a["status_counts"])]) + " |")
            if r.get("reason"):
                notes.append(f"- {g}: {r['reason']}")
        run_groups = [g for g, r in d["groups"].items() if "aggregate" in r]
        if run_groups:
            heads = ["A (whole-corpus recall / precision)" if g == "A" else f"{g} (recall@k / precision@k)"
                     for g in run_groups]
            lines += ["", "Recall / precision by category:", "",
                      "| category | n | " + " | ".join(heads) + " |", "|---|---|" + "---|" * len(run_groups)]
            for c, n in sorted(d["categories"].items()):
                cells = [f"{_v(d['groups'][g]['aggregate']['by_category'][c]['recall'], '{:.2f}')} / "
                         f"{_v(d['groups'][g]['aggregate']['by_category'][c]['precision'], '{:.2f}')}"
                         for g in run_groups]
                lines.append(f"| {c} | {n} | " + " | ".join(cells) + " |")
        lines += [""] + notes + [""]
    return "\n".join(lines)


def write_report(report: dict, out_dir: Path) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jp, mp = out_dir / "results.json", out_dir / "summary.md"
    jp.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    mp.write_text(markdown(report), encoding="utf-8")
    return jp, mp
