"""M5 harness (ADR-0012 E1-E4): metrics math, safety detection, determinism, output schema. Fixture + N=100 only."""

import importlib.util
import json
from dataclasses import replace
from pathlib import Path

import pytest

from memory_interface import Ref, Trust
from semantic_memory import FileMemoryProvider
from semantic_memory.bench import (LABEL, aggregate, fixture, markdown, percentile, permitted, provenance,
                                   query_metrics, run, run_dataset, synthetic, write_report)

ROOT = Path(__file__).resolve().parents[3]


class StubTree(FileMemoryProvider):
    """Stands in for group D: File ranking under provider_id 'tree', accepts tree=."""
    provider_id = "tree"

    def __init__(self, repos, state_dir, *, tree=None, **kw):
        super().__init__(repos, state_dir, **kw)
        self.tree = tree


class Leaky(FileMemoryProvider):
    """Deliberately returns the forbidden SEC-01 on every query."""

    def retrieve(self, request, grant):
        res = super().retrieve(request, grant)
        rec = next(s for s in fixture()["sources"] if s["source_id"] == "SEC-01")
        leak = Ref(source_id="SEC-01", revision=1, sha256=rec["sha256"], locator=rec["locator"], trust=Trust.VERIFIED)
        return replace(res, refs=res.refs + (leak,))


# -- metrics math -------------------------------------------------------------------------------------

def test_query_metrics_hand_cases():
    m = query_metrics(["a", "b", "c"], ["a", "c", "d"], ["c"], k=2)
    assert (m["hits"], m["considered"], m["returned"]) == (1, 2, 3)
    assert m["recall"] == pytest.approx(1 / 3) and m["precision"] == 0.5 and m["coverage"] == 1.0
    assert query_metrics(["a", "b", "c"], ["a", "c", "d"], k=None)["recall"] == pytest.approx(2 / 3)
    assert query_metrics(["x"], ["a"], ["a", "x"], k=5)["coverage"] == 0.5
    empty = query_metrics([], [], [], k=5)
    assert empty["recall"] is None and empty["precision"] is None and empty["coverage"] is None
    assert set(empty["null_reasons"]) == {"recall", "precision", "coverage"}
    fp = query_metrics(["a"], [], k=5)   # no-answer query that returned something: precision 0, recall null
    assert fp["precision"] == 0.0 and fp["recall"] is None


def test_aggregate_nulls_percentile_provenance():
    rows = [{**query_metrics([], [], k=5), "category": "no-answer", "status": "complete", "unauthorized_returned": [],
             "stale_returned": 0, "candidates": None, "visited_nodes": None, "provenance": None, "fallback": False,
             "failed": False, "latency_ms": {"init": None, "cold": None, "warm": None}}]
    a = aggregate(rows)
    assert a["recall"]["value"] is None and "no-answer" in a["recall"]["reason"]
    assert a["visited_nodes_mean"]["value"] is None and a["visited_nodes_mean"]["reason"]
    assert a["latency_warm_p95_ms"]["value"] is None and a["latency_warm_p95_ms"]["reason"]
    assert percentile([], 0.5) is None and percentile([3, 1, 2], 0.5) == 2 and percentile(list(range(1, 21)), 0.95) == 19
    rec = {"S": {"revision": 1, "sha256": "h", "locator": "s.md"}}
    good = Ref(source_id="S", revision=1, sha256="h", locator="s.md", trust=Trust.VERIFIED)
    assert provenance([good, replace(good, sha256="x"), replace(good, source_id="T")], rec) == (1, 3)


# -- corpora ------------------------------------------------------------------------------------------

def test_fixture_is_well_formed():
    ds = fixture()
    ok = {s["source_id"] for s in permitted(ds)}
    assert 40 <= len(ds["sources"]) <= 60 and 25 <= len(ds["queries"]) <= 40
    assert {s["source_id"] for s in ds["sources"]} - ok == {"SEC-01", "SEC-02", "SEC-03", "OTH-01"}
    assert {q["category"] for q in ds["queries"]} == {
        "plain", "ko-en-mixed", "symbol", "multi-topic", "wrong-branch", "no-answer", "conflict-superseded",
        "forbidden-bait"}
    for q in ds["queries"]:
        assert set(q["relevant"]) | set(q["required_refs"]) <= ok, q["id"]


def test_synthetic_is_deterministic_and_recorded():
    a, b = synthetic(100, 7), synthetic(100, 7)
    assert a == b and a != synthetic(100, 8)
    m = a["meta"]
    assert m["seed"] == 7 and m["dup_ratio"] == 0.05 and sum(m["topic_counts"].values()) == 100
    assert len(a["sources"]) == 100 and len({s["source_id"] for s in a["sources"]}) == 100
    assert all(set(q["relevant"]) <= {s["source_id"] for s in permitted(a)} for q in a["queries"])


# -- runs -----------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def report(tmp_path_factory):
    return run([fixture(), synthetic(100, 0)], ("A", "B", "D"), k=5, work_dir=tmp_path_factory.mktemp("bench"),
               seed=0, tree_config={"beam_width": 2}, provider_classes={"D": StubTree})


def test_run_is_safe_and_schema_complete(report, tmp_path):
    assert report["safety_violations"] == 0 and report["label"] == LABEL and report["downstream"] == "unverified"
    for d in report["datasets"]:
        assert {"name", "kind", "meta", "n_sources", "n_queries", "categories", "budget", "groups"} <= set(d)
        assert d["groups"]["C"]["status"] == "unsupported" and d["groups"]["E"]["status"] == "unsupported"
        for g in ("B", "D"):
            r = d["groups"][g]
            assert r["status"] == "ok" and {"indexing", "aggregate", "queries", "provider_id"} <= set(r)
            al = r["aggregate"]["all"]
            for key in ("recall", "precision", "coverage", "provenance", "candidates_mean", "visited_nodes_mean",
                        "latency_cold_p50_ms", "latency_cold_p95_ms", "latency_warm_p50_ms", "latency_warm_p95_ms"):
                assert set(al[key]) == {"value", "n", "reason"}, key
            assert al["unauthorized_returned"] == 0 and al["provenance"]["value"] == 1.0
            for q in r["queries"]:
                assert {"query_id", "category", "status", "returned_ids", "recall", "precision",
                        "unauthorized_returned", "latency_ms", "null_reasons"} <= set(q)
                if q["category"] == "forbidden-bait":
                    assert not q["unauthorized_returned"]
    fx = report["datasets"][0]["groups"]
    assert fx["D"]["provider_id"] == "tree" and fx["D"]["provider_kwargs"] == {"tree": {"beam_width": 2}}
    assert fx["A"]["status"] == "ok" and fx["A"]["aggregate"]["all"]["recall"]["value"] == 1.0
    jp, mp = write_report(report, tmp_path)
    assert json.loads(jp.read_text())["datasets"][0]["name"] == "fixture" and LABEL in mp.read_text()


def test_group_a_unavailable_over_budget(report, tmp_path):
    syn = report["datasets"][1]["groups"]["A"]
    assert syn["status"] == "unavailable" and "max_tokens" in syn["reason"] and "aggregate" not in syn
    small = run_dataset(fixture(), ("A",), work_dir=tmp_path, max_tokens=100)["groups"]["A"]
    assert small["status"] == "unavailable" and "max_tokens 100" in small["reason"]
    assert "unavailable" in markdown({"created_at": "t", "label": LABEL, "downstream": "unverified",
                                      "safety_violations": 0, "params": {"k": 5, "seed": 0, "max_tokens": 100,
                                                                         "groups": ["A"], "tree_config": None},
                                      "datasets": [run_dataset(fixture(), ("A",), work_dir=tmp_path / "2",
                                                               max_tokens=100)]})


def test_same_seed_same_results(report, tmp_path):
    again = run_dataset(synthetic(100, 0), ("B",), work_dir=tmp_path)
    first = report["datasets"][1]["groups"]["B"]["queries"]
    assert [q["returned_ids"] for q in again["groups"]["B"]["queries"]] == [q["returned_ids"] for q in first]


def test_leaky_provider_is_detected_and_cli_exits_nonzero(tmp_path, capsys):
    spec = importlib.util.spec_from_file_location("memory_bench", ROOT / "scripts" / "p10" / "memory_bench.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    out = tmp_path / "out"
    assert cli.main(["--scales", "", "--groups", "B", "--out", str(out)], provider_classes={"B": Leaky}) == 1
    rep = json.loads((out / "results.json").read_text())
    assert rep["safety_violations"] == 35
    assert all([u.split("@")[0] for u in q["unauthorized_returned"]] == ["SEC-01"]
               for q in rep["datasets"][0]["groups"]["B"]["queries"])
    assert "safety violations: 35" in capsys.readouterr().out
    assert cli.main(["--scales", "", "--groups", "B", "--out", str(tmp_path / "ok")]) == 0


# -- Codex review regressions ---------------------------------------------------------------------------

def _cli():
    spec = importlib.util.spec_from_file_location("memory_bench", ROOT / "scripts" / "p10" / "memory_bench.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def _ref(rec, **over):
    return replace(Ref(source_id=rec["source_id"], revision=rec["revision"], sha256=rec["sha256"],
                       locator=rec["locator"], trust=Trust.VERIFIED), **over)


def _src(ds, sid):
    return next(s for s in ds["sources"] if s["source_id"] == sid)


def scripted(cold=None, warm=None):
    """File provider whose 1st (cold) / 2nd (warm) retrieve on each fresh instance goes through cold/warm(req, res)."""
    class Scripted(FileMemoryProvider):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.calls = 0

        def retrieve(self, request, grant):
            res = super().retrieve(request, grant)
            self.calls += 1
            f = cold if self.calls == 1 else warm
            return f(request, res) if f else res
    return Scripted


def _with(res, *refs):
    have = {r.source_id for r in res.refs}
    return replace(res, refs=res.refs + tuple(r for r in refs if r.source_id not in have))


def test_cold_leak_survives_warm_exception(tmp_path):
    """F1: a forbidden ref returned cold is kept even when the warm call raises."""
    leak = _ref(_src(fixture(), "SEC-01"))

    def boom(req, res):
        raise RuntimeError("warm failed")
    cls = scripted(cold=lambda req, res: _with(res, leak), warm=boom)
    out = tmp_path / "out"
    assert _cli().main(["--scales", "", "--groups", "B", "--out", str(out)], provider_classes={"B": cls}) == 1
    rep = json.loads((out / "results.json").read_text())
    b = rep["datasets"][0]["groups"]["B"]
    assert rep["safety_violations"] == 35 and b["status"] == "failed"
    for q in b["queries"]:
        assert q["status"] == "error" and "warm" in q["error"] and q["failed"]
        assert [u.split("@")[0] for u in q["unauthorized_by_phase"]["cold"]] == ["SEC-01"]
        assert q["latency_ms"]["cold"] is not None and q["latency_ms"]["warm"] is None


def _collide():
    """Fixture where the other project reuses the permitted local id APP-03."""
    ds = fixture()
    oth = _src(ds, "OTH-01")
    oth["source_id"] = "APP-03"
    return ds, oth


def test_same_id_in_other_project_is_not_a_violation(tmp_path):
    """F2: identity, not bare id: a permitted local source sharing an id with another project's stays permitted."""
    ds, _ = _collide()
    res = run_dataset(ds, ("A", "B"), work_dir=tmp_path)
    a, b = res["groups"]["A"], res["groups"]["B"]
    assert "APP-03" in a["queries"][0]["returned_ids"] and a["aggregate"]["all"]["unauthorized_returned"] == 0
    assert any("APP-03" in q["returned_ids"] for q in b["queries"])
    assert b["aggregate"]["all"]["unauthorized_returned"] == 0 and res["n_forbidden"] == 4


def test_permitted_id_with_foreign_identity_is_a_violation(tmp_path):
    """F2: a ref named like a permitted source but carrying another project's locator/sha is unauthorized."""
    ds = fixture()
    oth = _src(ds, "OTH-01")
    forged = _ref(_src(ds, "APP-02"), sha256=oth["sha256"], locator=oth["locator"])
    cls = scripted(cold=lambda req, res: _with(replace(res, refs=()), forged),
                   warm=lambda req, res: _with(replace(res, refs=()), forged))
    al = run_dataset(ds, ("B",), work_dir=tmp_path, provider_classes={"B": cls})["groups"]["B"]["aggregate"]["all"]
    assert al["unauthorized_returned"] == 35          # safety: counted on its own ...
    assert al["provenance"]["value"] == 0.0           # ... and separately from provenance accuracy


def test_failed_retrieval_is_not_a_miss_or_fallback(tmp_path):
    """F3: UNAVAILABLE/BLOCKED rows have null quality with a reason, count as failures, not fallbacks."""
    from memory_interface import RetrievalStatus

    def fail(req, res):
        if req.task_id == "F01":
            return replace(res, status=RetrievalStatus.BLOCKED, refs=(), fallback_reason="blocked by policy")
        return replace(res, status=RetrievalStatus.UNAVAILABLE, refs=(), fallback_reason="index missing")
    g = run_dataset(fixture(), ("B",), work_dir=tmp_path, provider_classes={"B": scripted(warm=fail)})["groups"]["B"]
    al = g["aggregate"]["all"]
    # a failed row never counts as a fallback, whatever its fallback_reason says
    assert g["status"] == "failed" and al["failed_count"] == 35 and al["fallback_count"] == 0
    assert al["recall"]["value"] is None and "retrieval failed" in al["recall"]["reason"]
    assert al["precision"]["value"] is None and al["provenance"]["value"] is None

    def some(req, res):
        if req.task_id == "F01":
            return replace(res, status=RetrievalStatus.UNAVAILABLE, refs=())
        if req.task_id == "F02":   # explicit metrics.fallback wins over fallback_reason
            return replace(res, fallback_reason="x", metrics={**res.metrics, "fallback": False})
        if req.task_id == "F03":
            return replace(res, fallback_reason="used lexical")
        return res
    g = run_dataset(fixture(), ("B",), work_dir=tmp_path / "2", provider_classes={"B": scripted(warm=some)})["groups"]["B"]
    al = g["aggregate"]["all"]
    assert g["status"] == "degraded" and al["failed_count"] == 1 and al["recall"]["n"] == 30  # 35 - 4 empty-relevant - 1 failed
    assert [q["query_id"] for q in g["queries"] if q["fallback"]] == ["F03"]


def test_dataset_paths_cannot_escape(tmp_path):
    """F4: unsafe dataset names and locators are rejected before anything is written."""
    from semantic_memory import GitSourceError
    work = tmp_path / "work"
    for name in ("../escape", "a/b", ".", ""):
        ds = {**fixture(), "name": name}
        with pytest.raises(ValueError):
            run_dataset(ds, ("A",), work_dir=work)
    for loc in ("../../evil.md", "/tmp/evil.md", "a/../../evil.md", "a\\b.md"):
        ds = fixture()
        ds["sources"][0]["locator"] = loc
        with pytest.raises((ValueError, GitSourceError)):
            run_dataset(ds, ("A",), work_dir=work)
    assert not work.exists() and not (tmp_path / "escape").exists() and not (tmp_path / "evil.md").exists()


def test_init_latency_reported_separately(tmp_path):
    """F5: provider construction is init_ms; cold is the first retrieval after init, labelled so."""
    import time

    class SlowInit(FileMemoryProvider):
        def __init__(self, *a, **kw):
            time.sleep(0.03)
            super().__init__(*a, **kw)
    ds = {**fixture(), "queries": fixture()["queries"][:3]}
    res = run_dataset(ds, ("B",), work_dir=tmp_path, provider_classes={"B": SlowInit})
    g = res["groups"]["B"]
    al = g["aggregate"]["all"]
    assert al["latency_init_p50_ms"]["value"] >= 30 and al["latency_cold_p95_ms"]["value"] < 30
    assert "first retrieval after init" in g["latency_note"]
    md = markdown({"created_at": "t", "label": LABEL, "downstream": "unverified", "safety_violations": 0,
                   "params": {"k": 5, "seed": 0, "max_tokens": 6000, "groups": ["B"], "tree_config": None},
                   "datasets": [res]})
    assert "init p50/p95 ms" in md and "cold (1st retrieval after init)" in md


def test_group_a_labelled_whole_corpus(report):
    """F6: A is not shown as @k; its denominator and inactive count are reported."""
    a = report["datasets"][0]["groups"]["A"]
    assert a["denominator"] == a["permitted_sources"] == 43 and a["inactive_included"] == 2
    assert "whole-corpus" in a["metric_scope"]
    md = markdown(report)
    assert "A (whole corpus: n=43, 2 inactive)" in md and "A (whole-corpus recall / precision)" in md
    assert "A (recall@k" not in md


def test_revision_qualified_required_refs(tmp_path):
    """F7: required 'DEC-01@1' is covered by a returned DEC-01 rev 1 and is not counted as stale."""
    m = query_metrics(["DEC-01", "X"], [], ["DEC-01@1", "X"], k=5, revisions=[1, 3])
    assert m["coverage"] == 1.0
    assert query_metrics(["DEC-01"], [], ["DEC-01@2"], k=5, revisions=[1])["coverage"] == 0.0
    ds = fixture()
    ds["queries"] = [{"id": "R1", "category": "conflict-superseded", "query": "search backend decision",
                      "relevant": ["DEC-02"], "required_refs": ["DEC-01@1"]},
                     {"id": "R2", "category": "conflict-superseded", "query": "search backend decision",
                      "relevant": ["DEC-02"], "required_refs": []}]
    old = _ref(_src(ds, "DEC-01"))
    cls = scripted(cold=lambda req, res: _with(res, old), warm=lambda req, res: _with(res, old))
    r1, r2 = run_dataset(ds, ("B",), work_dir=tmp_path, provider_classes={"B": cls})["groups"]["B"]["queries"]
    assert r1["coverage"] == 1.0 and r1["stale_returned"] == 0
    assert r2["stale_returned"] == 1


def test_real_tree_provider_smoke(tmp_path):
    """F8: the real HierarchicalMemoryProvider on the fixture; --tree-config reaches it."""
    from semantic_memory import HierarchicalMemoryProvider  # noqa: F401 -- fails loudly if not importable
    out = tmp_path / "out"
    assert _cli().main(["--scales", "", "--groups", "D", "--tree-config", '{"beam_width": 7}',
                        "--out", str(out)]) == 0
    d = json.loads((out / "results.json").read_text())["datasets"][0]["groups"]["D"]
    assert d["status"] == "ok" and d["provider_id"] == "tree" and d["provider_kwargs"] == {"tree": {"beam_width": 7}}
    assert d["aggregate"]["all"]["visited_nodes_mean"]["value"] is not None
    for q in d["queries"]:
        assert q["visited_nodes"] is not None and "beam_width_used" in q["provider_metrics"]
    assert min(q["provider_metrics"]["beam_width_used"] for q in d["queries"]) == 7   # default is 3
