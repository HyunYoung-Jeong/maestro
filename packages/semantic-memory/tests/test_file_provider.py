"""FileMemoryProvider-specific tests: MEM-05, MEM-09, MEM-12, MEM-13 (dedup), catalog_from_docs, no model calls."""

import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from memory_interface import (
    AccessGrant,
    Budget,
    ContextLevel,
    InvalidRequest,
    RelatedRequest,
    RetrievalRequest,
    RetrievalStatus,
    SnapshotRequest,
    WriteStatus,
)
from memory_interface.contract import ALPHA, ACTIONS, CONTRACT_CHECKS, fixture, record
from semantic_memory import FileMemoryProvider, GitSourceError, catalog_from_docs
from semantic_memory import git_source
from test_contract_file import build, commit_files, git, new_repo

PKG = Path(__file__).resolve().parents[1] / "src" / "semantic_memory"
BUDGET = Budget(max_nodes=64, max_results=10, max_tokens=10_000, max_model_calls=0, max_elapsed_ms=10_000)


def grant(project_id=ALPHA, scopes=("research", "solver"), kinds=("decision", "knowledge", "architectural",
          "review", "handoff", "strategic", "episodic")):
    return AccessGrant(project_id=project_id, principal="t", job_id="J", role="lead", level=ContextLevel.L2,
                       allowed_scopes=tuple(scopes), allowed_source_kinds=tuple(kinds), destination="local",
                       allowed_actions=ACTIONS, policy_hash="p", expires_at="2999-01-01T00:00:00+00:00")


def snap(p, g, rev=1, project_id=ALPHA):
    return p.get_snapshot(SnapshotRequest(project_id=project_id, base_sha="b", approved_local_revision=rev), g)


def ask(s, query="", required=(), scope=("research", "solver"), project_id=ALPHA):
    return RetrievalRequest(project_id=project_id, run_id="r", task_id="T", snapshot_id=s.snapshot_id,
                            purpose="t", query=query, required_refs=tuple(required), scope=tuple(scope),
                            context_level=ContextLevel.L2, budget=BUDGET, request_id="R-1")


def ids(res):
    return [r.source_id for r in res.refs]


# -- MEM-09: derived index is rebuildable; failure is "unavailable", never 0 hits ----------------------

def test_mem09_index_loss_and_corruption_then_rebuild(tmp_path):
    p, stage, repos = build(fixture(), tmp_path)
    g = grant()
    s1 = snap(p, g)
    q = ask(s1, "convergence boundary 경계조건", required=["A-001"])
    before = p.retrieve(q, g)
    assert before.status == RetrievalStatus.COMPLETE and len(before.refs) >= 3
    new = record("K-001", "Convergence criteria changed: residual below 1e-10.", revision=2,
                 scope=("research", "solver"))
    rc = p.ingest(replace(_ingest_req(new), source_commit=stage(new)), g)
    assert rc.status == WriteStatus.APPLIED

    for damage in ("delete", "corrupt"):
        if damage == "delete":
            p.index_path.unlink()
        else:
            p.index_path.write_bytes(b"this is not a sqlite database" * 100)
        broken = p.retrieve(q, g)
        assert broken.status == RetrievalStatus.UNAVAILABLE and not broken.refs, damage
        assert broken.fallback_reason and "rebuild" in broken.fallback_reason
        # exact lookup does not depend on the index
        only_required = p.retrieve(ask(s1, required=["A-001", "K-001"]), g)
        assert only_required.status == RetrievalStatus.COMPLETE
        report = p.rebuild()
        assert report["failed"] == [] and report["indexed"] == 11  # 10 seeded + K-001@2
        assert p.retrieve(q, g).refs == before.refs, damage

    # catalog (snapshots, receipts) survives a restart; refs are identical
    p.close()
    again = FileMemoryProvider(repos, tmp_path / "state")
    assert snap(again, g) == s1
    assert again.retrieve(q, g).refs == before.refs


def _ingest_req(rec, key="ing", expected=1):
    from memory_interface import IngestRequest, Ref, Trust
    ref = Ref(source_id=rec["source_id"], revision=rec["revision"], sha256=rec["sha256"],
              locator=rec["locator"], trust=Trust(rec["trust"]))
    return IngestRequest(project_id=rec["project_id"], source_refs=(ref,), scope=tuple(rec["scope"]),
                         expected_revision=expected, idempotency_key=key, source_commit=None)


# -- MEM-12: Korean, symbols, mixed queries -----------------------------------------------------

KO_DOCS = [
    record("K-KO1", "# 경계조건과 수렴\n\n## 경계조건\n경계조건은 Dirichlet만 사용한다. 비정형 격자 위에서 계산한다.\n\n"
                    "## 수렴\n잔차 1e-8 이하. 발산 연산자 ∇·u = 0 을 만족해야 한다.\n"),
    record("K-KO2", "다중격자 전처리기(multigrid preconditioner)는 Poisson 방정식에 사용한다."),
    record("K-EN", "The velocity u is updated by Newton iteration; tolerance 1e-6."),
]

# query -> (expected ids, tokenizer label that must appear in the reason, or None for a documented miss)
MEM12_CASES = {
    "경계조건": (["K-KO1"], "trigram"),              # >=3 chars inside a longer token ("경계조건은")
    "전처리": (["K-KO2"], "trigram"),                # 3-char substring of "전처리기"
    "격자": (["K-KO1"], "unicode61"),                # 2-char standalone token
    "경계": (["K-KO1"], "unicode61-prefix"),         # 2-char prefix of "경계조건은" (fallback)
    "1e-8": (["K-KO1"], "trigram"),                  # not 1e-6
    "∇·u": (["K-KO1"], "trigram"),                   # symbols kept; must not hit "velocity u"
    "Poisson 전처리기": (["K-KO2"], "unicode61"),     # mixed English/Korean
    "multigrid": (["K-KO2"], "unicode61"),
    "조건": ([], None),     # DOCUMENTED MISS: 2-char mid-token ("경계조건은"); trigram needs >=3 chars
    "다중": (["K-KO2"], "unicode61-prefix"),  # 2-char prefix of "다중격자"
}


@pytest.mark.parametrize("tokenizers", [("unicode61", "trigram"), ("unicode61",), ("trigram",)])
def test_mem12_korean_and_symbol_queries(tmp_path, tokenizers):
    p, _, _ = build({"sources": KO_DOCS, "links": []}, tmp_path, tokenizers=tokenizers)
    g = grant()
    s = snap(p, g)
    table = {}
    for query in MEM12_CASES:
        res = p.retrieve(ask(s, query), g)
        assert res.status == RetrievalStatus.COMPLETE, query
        table[query] = (ids(res), [r.reason for r in res.refs], p.trace(res.trace_ref, g)["missed_terms"])
    if tokenizers == ("unicode61", "trigram"):
        for query, (want, label) in MEM12_CASES.items():
            got, reasons, missed = table[query]
            assert got == want, (query, got)
            if label:
                assert all(label in r for r in reasons), (query, reasons)
            else:
                assert missed == [query], "a miss must be recorded in the trace"
    elif tokenizers == ("unicode61",):
        assert table["전처리"][0] == []          # documented miss: unicode61 has no substring match ("전처리기")
        assert table["∇·u"][0] == ["K-KO1"]       # literal check stops the "u" false positive
        assert table["격자"][0] == ["K-KO1"] and table["1e-8"][0] == ["K-KO1"]
    else:
        assert table["격자"][0] == [] and table["경계"][0] == []  # documented: trigram needs >=3 chars
        assert table["경계조건"][0] == ["K-KO1"] and table["∇·u"][0] == ["K-KO1"]


# -- MEM-13-style dedup: several sections of one source hit -> one ref ---------------------------

def test_sections_of_one_source_are_deduped(tmp_path):
    doc = record("K-SEC", "# Solver\n## Setup\nsolver setup\n## Tuning\nsolver tuning\n## Limits\nsolver limits\n")
    p, _, _ = build({"sources": [doc, record("K-OTHER", "solver once")], "links": []}, tmp_path)
    g = grant()
    res = p.retrieve(ask(snap(p, g), "solver"), g)
    assert sorted(ids(res)) == ["K-OTHER", "K-SEC"]
    sec = next(r for r in res.refs if r.source_id == "K-SEC")
    assert sec.locator == doc["locator"] and sec.sha256 == doc["sha256"]
    assert "#setup" in sec.reason or "#solver" in sec.reason


def test_conflicting_official_records_are_surfaced(tmp_path):
    srcs = [record("D-1", "policy alpha", kind="decision", status="superseded"),
            record("D-2", "policy beta", kind="decision", supersedes="D-1@1"),
            record("D-3", "policy gamma", kind="decision", supersedes="D-1@1")]
    p, _, _ = build({"sources": srcs, "links": []}, tmp_path)
    g = grant()
    res = p.retrieve(ask(snap(p, g), "policy"), g)
    assert sorted(ids(res)) == ["D-2", "D-3"]
    assert any("conflict" in n and "D-2" in n and "D-3" in n for n in res.coverage_notes)


# -- MEM-05: locator escapes and working-tree tampering ---------------------------------------------

def test_mem05_locator_validation():
    for bad in ("/etc/passwd", "../x.md", "docs/../x.md", "docs//x.md", "./x.md", "docs\\x.md", ""):
        with pytest.raises(GitSourceError):
            git_source.check_locator(bad)
    assert git_source.check_locator("docs/memory/x.md") == "docs/memory/x.md"


def test_mem05_symlink_submodule_and_tampering(tmp_path):
    p, stage, repos = build(fixture(), tmp_path)
    repo = repos[ALPHA]
    g = grant()
    outside = tmp_path / "outside.md"
    outside.write_text("escaped secret")
    os.symlink(outside, repo / "docs/memory/LINK.md")
    os.symlink("../memory", repo / "docs/linkdir")
    sha = commit_files(repo, {}, "symlinks")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},docs/sub")
    git(repo, "commit", "-q", "-m", "gitlink")
    head = git(repo, "rev-parse", "HEAD")
    for loc in ("docs/memory/LINK.md", "docs/linkdir/K-001.md", "docs/sub", "docs/memory"):
        with pytest.raises(GitSourceError):
            git_source.read_blob(repo, head, loc)
        rec = {**record("K-LINK", "escaped secret"), "locator": loc}
        with pytest.raises(InvalidRequest):
            p.stage(rec, head)

    # working tree changed but not committed: bytes still come from the commit
    k1 = next(r for r in fixture()["sources"] if r["source_id"] == "K-001")
    (repo / k1["locator"]).write_text("TAMPERED-WORKTREE convergence")
    assert p.rebuild()["failed"] == []
    s = snap(p, g)
    assert p.retrieve(ask(s, "TAMPERED-WORKTREE"), g).refs == ()
    assert "K-001" in ids(p.retrieve(ask(s, "잔차"), g))
    tampered = record("K-001", "TAMPERED-WORKTREE convergence", revision=2, scope=("research", "solver"))
    with pytest.raises(InvalidRequest):  # uncommitted bytes cannot be staged
        p.stage(tampered, head)

    new = record("K-001", "Committed revision two.", revision=2, scope=("research", "solver"))
    good = stage(new)
    for commit, code in ((head, "source_bytes_unverified"), ("commit-1", "source_bytes_unverified"),
                         ("--output=/tmp/x", "source_bytes_unverified"), (None, "source_commit_required")):
        rc = p.ingest(replace(_ingest_req(new, key=f"k-{commit}"), source_commit=commit), g)
        assert (rc.status, rc.error_code) == (WriteStatus.REJECTED, code), commit
    rc = p.ingest(replace(_ingest_req(new, key="ok"), source_commit=good), g)
    assert rc.status == WriteStatus.APPLIED


# -- catalog_from_docs + derived links ----------------------------------------------------------

def test_catalog_from_docs_and_derived_links(tmp_path):
    repo = new_repo(tmp_path / "proj")
    sha = commit_files(repo, {
        "docs/decisions/ADR-0001-storage.md": "# ADR-0001 Storage\nUse SQLite WAL.\n",
        "docs/handoffs/2026-12-16-p3.md": "# Handoff\nSee ADR-0001-storage and [notes](../memory/knowledge/fts/ko.md).\n",
        "docs/memory/PROJECT.md": "# Project\nVision.\n",
        "docs/memory/ARCHITECTURE.md": "# Architecture\nComponents.\n",
        "docs/memory/knowledge/fts/ko.md": "# 한국어 FTS\ntrigram 토크나이저.\n",
        "docs/memory/lessons/l1.md": "# Lesson\nDo not trust the working tree.\n",
        "docs/other.md": "ignored",
        "README.md": "ignored",
    })
    os.symlink("../PROJECT.md", repo / "docs/memory/knowledge/link.md")
    sha = commit_files(repo, {}, "symlink")
    policy = {"scope": ["solver"], "allowed_destinations": ["local"]}
    recs = {r["source_id"]: r for r in catalog_from_docs(repo, sha, policy)}
    assert {sid: r["kind"] for sid, r in recs.items()} == {
        "ADR-0001-storage": "decision", "handoffs/2026-12-16-p3": "handoff", "memory/PROJECT": "strategic",
        "memory/ARCHITECTURE": "architectural", "memory/knowledge/fts/ko": "knowledge",
        "memory/lessons/l1": "episodic"}
    assert all(r["trust"] == "observed" for r in recs.values())  # never user_decision by default
    assert recs["memory/knowledge/fts/ko"]["title"] == "한국어 FTS"
    explicit = catalog_from_docs(repo, sha, {**policy, "trust": {"decision": "user_decision"}})
    assert next(r for r in explicit if r["kind"] == "decision")["trust"] == "user_decision"

    p = FileMemoryProvider({"p-docs": repo}, tmp_path / "state")
    p.seed("p-docs", sha, recs.values())
    g = grant("p-docs", scopes=("solver",))
    s = snap(p, g, project_id="p-docs")
    rel = p.get_related(RelatedRequest(
        project_id="p-docs", run_id="r", task_id="T", snapshot_id=s.snapshot_id, purpose="t",
        seed_refs=("handoffs/2026-12-16-p3",), max_depth=1, required_refs=(), scope=("solver",),
        context_level=ContextLevel.L2, budget=BUDGET, request_id="R"), g)
    assert sorted(ids(rel)) == ["ADR-0001-storage", "memory/knowledge/fts/ko"]
    res = p.retrieve(ask(s, "토크나이저", scope=("solver",), project_id="p-docs"), g)
    assert ids(res) == ["memory/knowledge/fts/ko"]


# -- no model calls: the only subprocess is git; no network modules ----------------------------------

def test_only_git_subprocesses_and_no_network(tmp_path, monkeypatch):
    calls = []
    real = subprocess.run

    def spy(argv, *a, **kw):
        calls.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(git_source.subprocess, "run", spy)

    def make(fx):
        p, stage, _ = build(fx, Path(str(tmp_path)) / str(len(calls)))
        return p, stage

    for check in CONTRACT_CHECKS:
        check(make)
    provider_calls = [c for c in calls if c[:2] != ["git", "-c"]]  # test helpers pass -c user.name
    assert provider_calls and all(c[0] == "git" for c in provider_calls)
    for src in PKG.glob("*.py"):
        text = src.read_text()
        assert not re.search(r"^\s*(import|from)\s+(socket|urllib|http|requests|ssl)\b", text, re.M), src
        if src.name != "git_source.py":
            assert "subprocess" not in text, src
