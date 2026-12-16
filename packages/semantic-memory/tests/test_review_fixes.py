"""Regressions for the independent P3 review (items 1-12). Each test fails on the pre-fix code."""

import sqlite3
import threading
from dataclasses import replace

import pytest

from memory_interface import AccessDenied, Budget, RelatedRequest, RetrievalStatus, WriteStatus, ContextLevel
from memory_interface.contract import ALPHA, fixture, record
from semantic_memory import FileMemoryProvider, file_provider, git_source
from test_contract_file import build, git
from test_file_provider import BUDGET, _ingest_req, ask, grant, ids, snap


def _related(s, seeds, depth=1, scope=("solver",)):
    return RelatedRequest(project_id=ALPHA, run_id="r", task_id="T", snapshot_id=s.snapshot_id, purpose="t",
                          seed_refs=tuple(seeds), max_depth=depth, required_refs=(), scope=tuple(scope),
                          context_level=ContextLevel.L2, budget=BUDGET, request_id="R")


# 1 -------------------------------------------------------------------------------------------
def test_request_filters_apply_before_fts_and_notes(tmp_path):
    base = [record("K-S", "solver residual tolerance", scope=("solver",)),
            record("D-2", "residual policy two", kind="decision", supersedes="D-1@1", scope=("solver",))]
    base += [record(f"F-{i}", f"filler note {i}", scope=("solver",)) for i in range(8)]  # keeps bm25 idf > 0
    extra = [record("D-1", "residual policy one", kind="decision", scope=("research",)),
             record("K-R", "residual residual research notes", scope=("research",)),
             record("K-X", "residual old", scope=("solver",), status="superseded")]
    g = grant()
    pa, _, _ = build({"sources": base + extra, "links": []}, tmp_path / "a")
    pb, _, _ = build({"sources": base, "links": []}, tmp_path / "b")
    ra = pa.retrieve(ask(snap(pa, g), "residual", scope=("solver",)), g)
    rb = pb.retrieve(ask(snap(pb, g), "residual", scope=("solver",)), g)
    assert not any("D-1" in n for n in ra.coverage_notes)
    assert ids(ra) == ids(rb) and [r.score for r in ra.refs] == [r.score for r in rb.refs]
    assert set(pa.trace(ra.trace_ref, g)["tokenizers"]) == {"K-S", "D-2"}


# 2 -------------------------------------------------------------------------------------------
def test_links_belong_to_their_source_revision(tmp_path):
    srcs = [record("S-1", "secret plan", scope=("solver", "secret")), record("K-T", "target", scope=("solver",))]
    p, stage, _ = build({"sources": srcs, "links": [{"project_id": ALPHA, "from": "S-1", "to": "K-T"}]}, tmp_path)
    wide = grant(scopes=("solver", "secret"))
    assert ids(p.get_related(_related(snap(p, wide), ["S-1"]), wide)) == ["K-T"]
    new = record("S-1", "published plan", revision=2, scope=("solver",))
    rc = p.ingest(replace(_ingest_req(new), scope=("solver", "secret"), source_commit=stage(new)), wide)
    assert rc.status == WriteStatus.APPLIED
    narrow = grant(scopes=("solver",))
    assert p.get_related(_related(snap(p, narrow, rev=2), ["S-1"]), narrow).refs == ()
    assert ids(p.get_related(_related(snap(p, wide), ["S-1"]), wide)) == ["K-T"]  # rev 1 keeps its link


# 3 -------------------------------------------------------------------------------------------
def test_traces_are_keyed_per_grant_and_need_that_grant(tmp_path):
    p, _, _ = build(fixture(), tmp_path)
    g1, g2 = grant(), grant(scopes=("solver",))
    s = snap(p, g1)
    r1 = p.retrieve(ask(s, "convergence"), g1)
    r2 = p.retrieve(ask(s, "convergence", scope=("solver",)), g2)  # same request_id "R-1"
    assert r1.trace_ref != r2.trace_ref
    assert p.trace(r1.trace_ref, g1)["returned"] == ids(r1)
    assert p.trace(r1.trace_ref, g2) is None
    with pytest.raises(AccessDenied):
        p.trace(r1.trace_ref, replace(g1, expires_at="2000-01-01T00:00:00+00:00"))


# 4 -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("same_key", [True, False])
def test_concurrent_writes_from_two_instances(tmp_path, monkeypatch, same_key):
    p, stage, repos = build(fixture(), tmp_path)
    new = record("K-010", "New knowledge note.", scope=("solver",))
    commit = stage(new)
    p.close()
    gate = threading.Barrier(2)
    real = file_provider.read_verified

    def slow(*a, **kw):  # make both writers reach the Git check before either publishes
        try:
            gate.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return real(*a, **kw)

    monkeypatch.setattr(file_provider, "read_verified", slow)
    out, errors = [], []

    def run(i):
        try:
            q = FileMemoryProvider(repos, tmp_path / "state")
            key = "dup" if same_key else f"k-{i}"
            out.append(q.ingest(replace(_ingest_req(new, key=key), source_commit=commit), grant()).status)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    other = WriteStatus.ALREADY_APPLIED if same_key else WriteStatus.CONFLICT
    assert sorted(out) == sorted([WriteStatus.APPLIED, other])
    q = FileMemoryProvider(repos, tmp_path / "state")
    assert q._local_revision(ALPHA) == 2


# 5 -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("damage", ["DELETE FROM chunks WHERE source_id='K-001'",
                                    "UPDATE chunks SET body='forged text' WHERE source_id='K-001'"])
def test_missing_or_altered_chunks_are_unavailable(tmp_path, damage):
    p, _, _ = build(fixture(), tmp_path)
    g = grant()
    conn = sqlite3.connect(p.index_path)
    with conn:
        conn.execute(damage)
    conn.close()
    res = p.retrieve(ask(snap(p, g), "convergence"), g)
    assert res.status == RetrievalStatus.UNAVAILABLE and not res.refs and "rebuild" in res.fallback_reason


# 6 -------------------------------------------------------------------------------------------
def test_snapshot_from_other_tokenizer_config_is_unavailable(tmp_path):
    p, _, repos = build(fixture(), tmp_path)
    g = grant()
    s = snap(p, g)
    p.close()
    q = FileMemoryProvider(repos, tmp_path / "state", tokenizers=("unicode61",))
    res = q.retrieve(ask(s, "convergence"), g)
    assert res.status == RetrievalStatus.UNAVAILABLE and "index_version" in res.fallback_reason
    assert q.retrieve(ask(s, required=["K-001"]), g).status == RetrievalStatus.COMPLETE


# 7 -------------------------------------------------------------------------------------------
def test_git_replace_objects_are_ignored(tmp_path):
    p, _, repos = build(fixture(), tmp_path)
    repo = repos[ALPHA]
    loc = "docs/memory/K-001.md"
    head = git(repo, "rev-parse", "HEAD")
    original = git_source.read_blob(repo, head, loc)
    fake = (tmp_path / "fake.txt")
    fake.write_text("REPLACED convergence text")
    git(repo, "replace", git(repo, "rev-parse", f"HEAD:{loc}"), git(repo, "hash-object", "-w", str(fake)))
    assert "REPLACED" in git(repo, "cat-file", "blob", f"HEAD:{loc}")  # plain git honours the replace ref
    assert git_source.read_blob(repo, head, loc) == original
    assert p.rebuild()["failed"] == []


# 8 -------------------------------------------------------------------------------------------
def test_fts_input_cannot_break_queries_and_errors_are_unavailable(tmp_path, monkeypatch):
    p, _, _ = build(fixture(), tmp_path)
    g = grant()
    s = snap(p, g)
    res = p.retrieve(ask(s, "abc\x00x convergence"), g)
    assert res.status == RetrievalStatus.COMPLETE and "K-001" in ids(res)
    monkeypatch.setattr(file_provider, "_fts_phrase", lambda term: '"unterminated')
    res = p.retrieve(ask(s, "convergence"), g)
    assert res.status == RetrievalStatus.UNAVAILABLE and not res.refs and res.fallback_reason


# 9 -------------------------------------------------------------------------------------------
def test_rebuild_reports_index_write_failure(tmp_path, monkeypatch):
    p, _, _ = build(fixture(), tmp_path)

    def broken():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(p, "_index", broken)
    report = p.rebuild()
    assert report["indexed"] == 0 and any("index write failed" in f for f in report["failed"])


# 11 ------------------------------------------------------------------------------------------
def test_duplicate_refs_in_one_ingest(tmp_path):
    p, stage, _ = build(fixture(), tmp_path)
    g = grant()
    new = record("K-010", "New knowledge note.", scope=("solver",))
    req = replace(_ingest_req(new), source_commit=stage(new))
    ref = req.source_refs[0]
    rc = p.ingest(replace(req, source_refs=(ref, ref)), g)
    assert rc.status == WriteStatus.APPLIED and rc.source_revision == 2
    clash = p.ingest(replace(req, idempotency_key="two", expected_revision=2,
                             source_refs=(ref, replace(ref, sha256="0" * 64))), g)
    assert (clash.status, clash.error_code) == (WriteStatus.REJECTED, "duplicate_source_in_request")


# 12 ------------------------------------------------------------------------------------------
def test_required_refs_block_even_when_index_unavailable(tmp_path):
    p, _, _ = build(fixture(), tmp_path)
    g = grant()
    s = snap(p, g)
    p.index_path.unlink()
    tiny = Budget(max_nodes=64, max_results=10, max_tokens=1, max_model_calls=0, max_elapsed_ms=10_000)
    res = p.retrieve(replace(ask(s, "convergence", required=["K-001"]), budget=tiny), g)
    assert res.status == RetrievalStatus.BLOCKED and res.required_missing == ("K-001",)
    res = p.retrieve(ask(s, "convergence", required=["K-001"]), g)
    assert res.status == RetrievalStatus.UNAVAILABLE
