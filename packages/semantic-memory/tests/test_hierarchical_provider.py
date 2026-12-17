"""HierarchicalMemoryProvider-specific tests: MEM-03 (tree), MEM-09, MEM-11, MEM-12, MEM-13, T5, pinning."""

import json
import sqlite3
from dataclasses import replace

import pytest

from memory_interface import Budget, RetrievalStatus
from memory_interface.contract import fixture, record
from semantic_memory import FileMemoryProvider, HierarchicalMemoryProvider, TreeError, validate_tree
from semantic_memory import hierarchical_provider as hp
from test_contract_tree import build
from test_file_provider import KO_DOCS, MEM12_CASES, ask, grant, ids, snap

COMPLETE, PARTIAL = RetrievalStatus.COMPLETE, RetrievalStatus.PARTIAL


def at(rec, locator):
    return {**rec, "locator": locator}


FILLER = "mesh mesh grid grid solver solver residual residual timestep timestep norm norm flux flux cell cell"
# root -> {decisions, stability (dir label matches "stability", sources don't), lessons (body mentions it once)}
CORPUS = [
    at(record("D-DIR", "# Boundary\nDirichlet boundary only.", kind="decision", title="Boundary policy"),
       "docs/decisions/D-DIR.md"),
    at(record("K-STAB", "# Timestep notes\nCFL number limits the timestep. solver timestep.", title="Timestep notes"),
       "docs/memory/stability/notes.md"),
    at(record("K-MG", "# Multigrid\nmultigrid preconditioner for the solver.", title="Multigrid"),
       "docs/memory/stability/mg.md"),
    at(record("E-LES", f"# Lesson one\n{FILLER}\nWe lost stability once.", kind="episodic", title="Lesson one"),
       "docs/memory/lessons/l1.md"),
]


def req(s, query, *, calls=0, nodes=64, **kw):
    budget = Budget(max_nodes=nodes, max_results=10, max_tokens=10_000, max_model_calls=calls, max_elapsed_ms=10_000)
    return replace(ask(s, query, **kw), budget=budget)


def stored(p, s):
    return hp._flatten(p._load_tree(s))


# -- MEM-13: invariants, corrupt trees, dedup ------------------------------------------------------

def test_stored_tree_invariants(tmp_path):
    p, _, _ = build(fixture(), tmp_path, tree={"max_children": 2})
    g = grant()
    s = snap(p, g)
    nodes, edges, members = stored(p, s)
    all_ids = {r["source_id"] for r in fixture()["sources"] if r["project_id"] == "p-alpha"}
    root = validate_tree(nodes, edges, members, all_ids)
    assert nodes[root][0] == "root" and sorted(s for _, s in members) == sorted(all_ids)
    children = {}
    for parent, child in edges:
        children.setdefault(parent, []).append(child)
    assert any(nodes[n][0] == "split" for n in nodes)  # 8 sources, max_children=2 -> keyword splits
    for n in nodes:
        assert len(children.get(n, [])) + sum(1 for m, _ in members if m == n) <= 2, n


@pytest.mark.parametrize("damage, message", [
    ("cycle", "cycle"), ("two_parents", "two parents"), ("dangling_source", "dangling source"),
    ("dangling_edge", "dangling edge"), ("twice", "member of 2 nodes"), ("unreached", "not reachable"),
    ("two_roots", "one root"),
])
def test_validate_rejects_corrupt_trees(damage, message):
    nodes = {"R": ("root", ""), "A": ("kind", "a"), "B": ("dir", "b"), "C": ("dir", "c")}
    edges = [("R", "A"), ("A", "B"), ("A", "C")]
    members = [("B", "s1"), ("C", "s2")]
    sources = {"s1", "s2"}
    assert validate_tree(nodes, edges, members, sources) == "R"
    if damage == "cycle":
        nodes = {**nodes, "X": ("dir", "x"), "Y": ("dir", "y")}
        edges = edges + [("X", "Y"), ("Y", "X")]
    elif damage == "two_parents":
        edges = edges + [("B", "C")]
    elif damage == "dangling_source":
        members = members + [("C", "s9")]
    elif damage == "dangling_edge":
        edges = edges + [("C", "nope")]
    elif damage == "twice":
        members = members + [("A", "s1")]
    elif damage == "unreached":
        sources = sources | {"s3"}
    elif damage == "two_roots":
        nodes = {**nodes, "Z": ("dir", "z")}
    with pytest.raises(TreeError, match=message):
        validate_tree(nodes, edges, members, sources)


def test_corrupt_stored_tree_is_unavailable_then_rebuilt(tmp_path, monkeypatch):
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    before = p.retrieve(ask(s, "multigrid"), g)
    assert ids(before) == ["K-MG"]
    ir = p._index_revision(s.project_id, s.local_revision, s.source_manifest_hash)
    nodes, edges, members = stored(p, s)
    root = next(n for n, (k, _) in nodes.items() if k == "root")
    leaf = next(n for n, _ in members)
    # a second parent, with the digest recomputed so the validator (not the digest) must catch it
    conn = sqlite3.connect(p.index_path)
    with conn:
        conn.execute("INSERT INTO tree_edges VALUES (?,?,?)", (ir, root, leaf) if (root, leaf) not in edges
                     else (ir, leaf, root))
        e2 = sorted(conn.execute("SELECT parent_id, child_id FROM tree_edges WHERE index_revision=?", (ir,)))
        conn.execute("UPDATE tree_revisions SET digest=? WHERE index_revision=?",
                     (hp._hash_json([sorted(nodes.items()), [list(e) for e in e2], [list(m) for m in members]]), ir))
    conn.close()
    broken = p.retrieve(ask(s, "multigrid"), g)
    assert broken.status == RetrievalStatus.UNAVAILABLE and "invalid" in broken.fallback_reason
    assert "rebuild" in broken.fallback_reason and not broken.refs
    assert p.retrieve(ask(s, required=["K-MG"]), g).status == COMPLETE  # exact lookup needs no index
    report = p.rebuild()
    assert report["failed"] == [] and report["trees"] == 1
    assert p.retrieve(ask(s, "multigrid"), g).refs == before.refs

    # validation runs before writing: a builder that drops a source never publishes a tree
    real = hp.build_tree
    monkeypatch.setattr(hp, "build_tree", lambda state, mc: real(dict(list(state.items())[1:]), mc))
    report = p.rebuild()
    assert any("not reachable" in f for f in report["failed"]) and report["trees"] == 0
    assert p.retrieve(ask(s, "multigrid"), g).status == RetrievalStatus.UNAVAILABLE


def test_stale_index_unavailable_and_rebuild_restores(tmp_path):
    p, _, repos = build(fixture(), tmp_path)
    g = grant()
    s = snap(p, g)
    q = ask(s, "convergence boundary 경계조건")
    before = p.retrieve(q, g)
    assert before.status in (COMPLETE, PARTIAL) and before.refs
    conn = sqlite3.connect(p.index_path)
    with conn:
        conn.execute("UPDATE semantic_nodes SET label='tampered'")
    conn.close()
    altered = p.retrieve(q, g)
    assert altered.status == RetrievalStatus.UNAVAILABLE and "missing or invalid" in altered.fallback_reason
    p.index_path.unlink()
    assert p.retrieve(q, g).status == RetrievalStatus.UNAVAILABLE
    assert p.rebuild()["failed"] == []
    again = p.retrieve(q, g)
    assert again.refs == before.refs and again.metrics == before.metrics


def test_switch_from_file_provider_builds_missing_trees(tmp_path):
    from test_contract_file import build as build_file
    fp, _, repos = build_file({"sources": CORPUS, "links": []}, tmp_path)
    fp.close()
    p = HierarchicalMemoryProvider(repos, tmp_path / "state")
    g = grant()
    assert ids(p.retrieve(ask(snap(p, g), "multigrid"), g)) == ["K-MG"]


def test_source_reached_through_several_paths_is_returned_once(tmp_path):
    doc = at(record("K-SEC", "# Stability\n## Setup\nsolver stability\n## Tuning\nstability tuning\n",
                    title="Stability sections"), "docs/memory/stability/sec.md")
    p, _, _ = build({"sources": CORPUS + [doc], "links": []}, tmp_path, tree={"beam_width": 1})
    g = grant()
    res = p.retrieve(ask(snap(p, g), "stability solver"), g)
    assert len(ids(res)) == len(set(ids(res))) and "K-SEC" in ids(res)


# -- determinism ---------------------------------------------------------------------------

def test_deterministic_tree_and_results(tmp_path):
    runs = []
    for name in ("a", "b"):
        p, _, _ = build({"sources": list(reversed(CORPUS)) if name == "b" else CORPUS, "links": []},
                        tmp_path / name, tree={"max_children": 2})
        g = grant()
        s = snap(p, g)
        out = [stored(p, s)]
        for q in ("stability", "solver", "dirichlet multigrid", "zzqx"):
            r = p.retrieve(ask(s, q), g)
            t = p.trace(r.trace_ref, g)
            out.append((r.refs, r.status, r.metrics, r.coverage_notes, r.fallback_reason, t["path"]))
        runs.append(out)
    assert runs[0] == runs[1]


# -- MEM-03 for the tree: forbidden sources change nothing observable ------------------------------

def test_forbidden_sources_do_not_shape_labels_scores_traces_or_metrics(tmp_path):
    marker = "SECRET-MARKER-7f3a"
    forbidden = [
        at(record("K-SCOPE", f"{marker} stability solver multigrid", scope=("secret",)),
           "docs/memory/stability/secret.md"),
        at(record("A-KIND", f"{marker} stability dirichlet", kind="architectural"), "docs/arch/a.md"),
        at(record("K-OLD", f"{marker} stability solver", status="superseded"), "docs/memory/stability/old.md"),
        at(record("K-DEST", f"{marker} multigrid solver", destinations=("claude",)), "docs/memory/stability/d.md"),
    ] + [at(record(f"E-X{i}", f"{marker} solver lesson {i}", kind="episodic", scope=("secret",)),
            f"docs/memory/lessons/x{i}.md") for i in range(5)]
    g = grant(kinds=("decision", "knowledge", "episodic"))
    outs = []
    for name, srcs in (("base", CORPUS), ("full", CORPUS + forbidden)):
        seen = []

        def reranker(query, cands, seen=seen):
            seen.append(cands)
            return [c["id"] for c in cands]

        p, _, _ = build({"sources": srcs, "links": []}, tmp_path / name,
                        tree={"max_children": 3, "beam_width": 1, "reranker": ("spy@1", reranker)})
        s = snap(p, g)
        rows = []
        for q in ("stability", "solver", "dirichlet multigrid", marker, "zzqx", "lesson"):
            r = p.retrieve(req(s, q, calls=3, scope=("solver",)), g)
            rows.append((r.refs, r.status, r.metrics, r.coverage_notes, r.fallback_reason, p.trace(r.trace_ref, g)))
        outs.append((rows, seen))
    assert outs[0] == outs[1]
    # the marker query echoes its own term in missed_terms; every other output must not contain it
    others = [r for i, r in enumerate(outs[1][0]) if i != 3]
    blob = json.dumps([[(list(map(str, r[0])), *r[2:]) for r in others], outs[1][1]], ensure_ascii=False)
    assert marker not in blob and "K-SCOPE" not in blob and "docs/arch" not in blob
    assert outs[1][1], "the reranker was called with permitted candidates"


# -- MEM-11: wrong branch, widening, fallback, no answer, multi-topic, ambiguous ----------------------

def scenario(tmp_path, query, **tree):
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path, tree=tree)
    g = grant()
    r = p.retrieve(ask(snap(p, g), query), g)
    return r, p.trace(r.trace_ref, g)


def test_mem11_wrong_branch_recovered_by_widening(tmp_path):
    r, t = scenario(tmp_path, "stability")
    assert r.status == COMPLETE and ids(r) == ["E-LES"]
    assert r.metrics["beam_width_used"] == 6 and r.metrics["fallback"] is False and r.fallback_reason is None
    assert any("widened to 6" in n for n in r.coverage_notes) and t["beam_attempts"] == 2


def test_mem11_fallback_when_the_beam_cannot_widen(tmp_path):
    r, _ = scenario(tmp_path, "stability", max_visited=2)
    assert r.status == COMPLETE and ids(r) == ["E-LES"]
    assert r.metrics["fallback"] is True and "global lexical" in r.fallback_reason
    assert any("global lexical" in n for n in r.coverage_notes) and r.metrics["visited_nodes"] == 2


def test_mem11_truncated_without_fallback_is_partial_and_no_answer_is_complete(tmp_path):
    off, _ = scenario(tmp_path / "off", "stability", max_visited=2, fallback=False)
    # the visit cap stopped the search and nothing rescued it: PARTIAL even with zero hits (finding 7)
    assert off.status == PARTIAL and not off.refs and off.metrics["fallback"] is False
    assert off.fallback_reason is None and any("fallback is off" in n for n in off.coverage_notes)
    assert any("visit limit 2" in n for n in off.coverage_notes)
    none, _ = scenario(tmp_path / "none", "zzqx-nothing")
    assert none.status == COMPLETE and not none.refs and none.metrics["fallback"] is True
    assert none.metrics["beam_width_used"] == 6  # widened first, then fell back, then found nothing


def test_mem11_multi_topic_and_ambiguous(tmp_path):
    multi, t = scenario(tmp_path / "multi", "dirichlet multigrid")
    # non-matching branches (lessons) were not searched: PARTIAL, never COMPLETE (review F2)
    assert multi.status == PARTIAL and sorted(ids(multi)) == ["D-DIR", "K-MG"]
    assert any("branches whose descriptors did not match" in n for n in multi.coverage_notes)
    assert len(t["path"][0]) == 2 and multi.metrics["fallback"] is False
    amb, t = scenario(tmp_path / "amb", "solver", beam_width=1)
    assert amb.status == PARTIAL and amb.refs and amb.metrics["beam_width_used"] == 1
    assert any("ambiguous" in n for n in amb.coverage_notes) and amb.metrics["fallback"] is False
    wide, _ = scenario(tmp_path / "wide", "solver")
    assert wide.status == PARTIAL and set(ids(amb)) < set(ids(wide)) == {"E-LES", "K-MG", "K-STAB"}


# -- T5: reranker within the model-call budget -------------------------------------------------------

@pytest.mark.parametrize("calls", [0, 1, 5])
def test_reranker_never_exceeds_model_call_budget(tmp_path, calls):
    made = []

    def reranker(query, cands):
        made.append(cands)
        assert all(set(c) == {"id", "title", "descriptor"} for c in cands)
        return [c["id"] for c in reversed(cands)]

    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path, tree={"reranker": ("spy@1", reranker)})
    g = grant()
    r = p.retrieve(req(snap(p, g), "stability", calls=calls), g)
    assert r.metrics["model_calls"] == len(made) <= calls
    assert ids(r) == ["E-LES"]
    if calls >= 2:
        assert len(made) == 2  # one ranking level per beam attempt


@pytest.mark.parametrize("bad", ["raise", "not-a-list", "unknown-id", "duplicates"])
def test_failing_reranker_keeps_deterministic_order(tmp_path, bad):
    def reranker(query, cands):
        if bad == "raise":
            raise RuntimeError("model down")
        return {"not-a-list": "x", "unknown-id": ["N-nope"], "duplicates": [cands[0]["id"]] * 2}[bad]

    plain, _ = scenario(tmp_path / "plain", "solver", beam_width=1)
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path / "bad", tree={"beam_width": 1, "reranker": ("bad@1", reranker)})
    g = grant()
    r = p.retrieve(req(snap(p, g), "solver", calls=3), g)
    assert r.refs == plain.refs and r.metrics["model_calls"] == 1
    assert any("reranker failed" in n for n in r.coverage_notes)


def test_reranker_order_steers_the_beam(tmp_path):
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path,
                    tree={"beam_width": 1, "reranker": ("rev@1", lambda q, c: [x["id"] for x in reversed(c)])})
    g = grant()
    s = snap(p, g)
    det = p.retrieve(req(s, "solver"), g)
    steered = p.retrieve(req(s, "solver", calls=1), g)
    assert steered.metrics["model_calls"] == 1 and ids(det) != ids(steered)


# -- MEM-12: Korean/English and symbol terms (File's fixtures) ------------------------------------------

def test_mem12_korean_and_symbol_queries(tmp_path):
    p, _, _ = build({"sources": KO_DOCS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    for query, (want, label) in MEM12_CASES.items():
        res = p.retrieve(ask(s, query), g)
        assert res.status == COMPLETE and ids(res) == want, query
        if label:
            assert all(label in r.reason for r in res.refs), query
        else:
            assert p.trace(res.trace_ref, g)["missed_terms"] == [query]


# -- pinning and config -----------------------------------------------------------------------------

def test_index_version_pins_tree_settings(tmp_path):
    p, _, repos = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    assert ":tree1:w3:d6:c8:v64:f1" in s.index_version and s.provider_id == "tree"
    other = HierarchicalMemoryProvider(repos, tmp_path / "state", tree={"beam_width": 2})
    pinned = other.retrieve(ask(s, "multigrid"), g)
    assert pinned.status == RetrievalStatus.UNAVAILABLE and "index_version" in pinned.fallback_reason
    assert other.retrieve(ask(s, required=["K-MG"]), g).status == COMPLETE
    assert ids(other.retrieve(ask(snap(other, g), "multigrid"), g)) == ["K-MG"]  # its own trees exist
    plain = FileMemoryProvider(repos, tmp_path / "state")
    assert plain.retrieve(ask(s, "multigrid"), g).status == RetrievalStatus.UNAVAILABLE
    assert snap(plain, g).snapshot_id != s.snapshot_id


@pytest.mark.parametrize("bad", [{"bogus": 1}, {"beam_width": 0}, {"max_children": 1}, {"fallback": "yes"},
                                 {"max_depth": True}, {"reranker": 3}, {"reranker": lambda q, c: c},
                                 {"reranker": ("bad id!", lambda q, c: c)}, {"reranker": ("", lambda q, c: c)}])
def test_tree_settings_are_validated(tmp_path, bad):
    with pytest.raises(ValueError):
        HierarchicalMemoryProvider({}, tmp_path, tree=bad)


def test_publish_builds_the_new_revision_tree(tmp_path):
    p, stage, _ = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    new = at(record("K-NEW", "# Smoother\nJacobi smoother for multigrid.", title="Smoother"),
             "docs/memory/stability/smoother.md")
    from test_file_provider import _ingest_req
    rc = p.ingest(replace(_ingest_req(new), source_commit=stage(new)), g)
    assert rc.source_revision == 2
    r = p.retrieve(ask(snap(p, g, rev=2), "smoother"), g)
    assert ids(r) == ["K-NEW"] and r.metrics["fallback"] is False


# -- review fixes -----------------------------------------------------------------------------------

UNAVAILABLE = RetrievalStatus.UNAVAILABLE
GENERIC = "index unavailable: tree index is missing or invalid; run rebuild()"
HIDDEN = at(record("K-HID", "# Hidden\nhidden multigrid notes", scope=("secret",), title="Hidden"),
            "docs/memory/SECRET-FOLDER/h.md")


def tamper(p, s, sql, *args):
    """Run ``sql`` (its last parameter is the index revision) on the stored tree of ``s`` and
    recompute the digest, so only a content check can catch the change."""
    ir = p._index_revision(s.project_id, s.local_revision, s.source_manifest_hash)
    conn = sqlite3.connect(p.index_path)
    with conn:
        conn.execute(sql, (*args, ir))
        nodes = {n: (k, lbl) for n, k, lbl in conn.execute(
            "SELECT node_id, node_kind, label FROM semantic_nodes WHERE index_revision=?", (ir,))}
        edges = sorted(conn.execute("SELECT parent_id, child_id FROM tree_edges WHERE index_revision=?", (ir,)))
        members = sorted(conn.execute("SELECT node_id, source_id FROM node_sources WHERE index_revision=?", (ir,)))
        conn.execute("UPDATE tree_revisions SET digest=? WHERE index_revision=?", (hp._hash_json(
            [sorted(nodes.items()), [list(e) for e in edges], [list(m) for m in members]]), ir))
    conn.close()
    return ir


def test_valid_stored_tree_cannot_put_permitted_sources_under_forbidden_labels(tmp_path):
    """Finding 1: membership is checked against the catalog, not against the stored rows."""
    p, _, _ = build({"sources": CORPUS + [HIDDEN], "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    assert ids(p.retrieve(ask(s, "multigrid"), g)) == ["K-MG"]
    ir = p._index_revision(s.project_id, s.local_revision, s.source_manifest_hash)
    conn = sqlite3.connect(p.index_path)
    secret = conn.execute("SELECT node_id FROM semantic_nodes WHERE index_revision=? AND label='SECRET-FOLDER'",
                          (ir,)).fetchone()[0]
    conn.close()
    tamper(p, s, "UPDATE node_sources SET node_id=? WHERE source_id='K-MG' AND index_revision=?", secret)
    r = p.retrieve(ask(s, "multigrid"), g)
    assert r.status == UNAVAILABLE and not r.refs and r.fallback_reason == GENERIC
    assert "SECRET" not in json.dumps(p.trace(r.trace_ref, g))


def test_invalid_tree_errors_name_no_source(tmp_path):
    """Finding 2: callers get a generic reason; the forbidden source id stays out of it."""
    p, _, _ = build({"sources": CORPUS + [HIDDEN], "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    root = next(n for n, (k, _) in stored(p, s)[0].items() if k == "root")
    tamper(p, s, "INSERT INTO node_sources VALUES (?2, ?1, 'K-HID')", root)
    r = p.retrieve(ask(s, "multigrid"), g)
    assert r.status == UNAVAILABLE and r.fallback_reason == GENERIC and "K-HID" not in json.dumps(r.coverage_notes)


@pytest.mark.parametrize("case", ["edge_null", "label_blob", "member_blob"])
def test_malformed_stored_rows_are_unavailable(tmp_path, case):
    """Finding 5: NULLs and odd types map to a sanitized unavailable, never a TypeError."""
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    table, col, value, where = {
        "edge_null": ("tree_edges", "child_id", None,
                      "parent_id=(SELECT parent_id FROM tree_edges GROUP BY parent_id HAVING count(*) > 1)"),
        "label_blob": ("semantic_nodes", "label", b"\x00", "node_kind='dir'"),
        "member_blob": ("node_sources", "source_id", b"K-MG", "source_id='K-MG'")}[case]
    conn = sqlite3.connect(p.index_path)
    with conn:  # a table without the NOT NULL constraints (e.g. written by an older build)
        conn.executescript(f"CREATE TABLE weak AS SELECT * FROM {table}; DROP TABLE {table}; "
                           f"ALTER TABLE weak RENAME TO {table};")
        conn.execute(f"UPDATE {table} SET {col}=? WHERE rowid=(SELECT min(rowid) FROM {table} WHERE {where})",
                     (value,))
    conn.close()
    r = p.retrieve(ask(s, "multigrid"), g)
    assert r.status == UNAVAILABLE and r.fallback_reason == GENERIC


def test_tree_tables_reject_nulls(tmp_path):
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path)
    conn = p._index()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO tree_edges VALUES ('ir', 'N-x', NULL)")
    conn.close()


def test_budget_max_nodes_caps_visits_across_attempts(tmp_path):
    """Finding 6: visit limit = min(budget.max_nodes, max_visited); 0 visits no node."""
    p, _, repos = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    assert p.retrieve(req(s, "stability"), g).metrics["visited_nodes"] > 2  # widening visits every node
    two = p.retrieve(req(s, "stability", nodes=2), g)
    assert two.metrics["visited_nodes"] == 2 and two.metrics["fallback"] is True and two.status == COMPLETE
    zero = p.retrieve(req(s, "stability", nodes=0), g)
    assert zero.metrics["visited_nodes"] == 0 and zero.metrics["fallback"] is True and ids(zero) == ["E-LES"]
    off = HierarchicalMemoryProvider(repos, tmp_path / "state", tree={"fallback": False})
    s_off = snap(off, g)
    none = off.retrieve(req(s_off, "stability", nodes=0), g)
    assert none.status == PARTIAL and not none.refs and none.metrics["visited_nodes"] == 0
    assert any("visit limit 0" in n for n in none.coverage_notes)


DEEP = at(record("K-DEEP", "# Deep\nmultigrid deep notes", title="Deep"), "docs/memory/stability/deep/inner/d.md")


def test_depth_truncation_is_partial_unless_the_fallback_ran(tmp_path):
    """Finding 7: max_depth stopping the descent is reported, with or without hits."""
    def run(name, query, **tree):
        p, _, _ = build({"sources": CORPUS + [DEEP], "links": []}, tmp_path / name, tree=tree)
        g = grant()
        return p.retrieve(ask(snap(p, g), query), g)

    full = run("full", "deep")
    assert full.status == PARTIAL and ids(full) == ["K-DEEP"] and full.metrics["fallback"] is False
    off = run("off", "deep", max_depth=1, fallback=False)
    assert off.status == PARTIAL and not off.refs and any("max_depth=1" in n for n in off.coverage_notes)
    hits = run("hits", "multigrid deep", max_depth=1, fallback=False)
    assert hits.status == PARTIAL and ids(hits) == ["K-MG"]
    rescued = run("rescued", "deep", max_depth=1)
    assert rescued.status == COMPLETE and rescued.metrics["fallback"] is True and ids(rescued) == ["K-DEEP"]


def test_file_rejects_non_string_metadata(tmp_path):
    """Finding 8 (File): non-string title/kind/source_id are rejected before commit. File's own
    index would fail on them too (chunks.title is NOT NULL)."""
    from memory_interface import InvalidRequest
    from test_contract_file import build as build_file
    fp, stage, _ = build_file({"sources": CORPUS, "links": []}, tmp_path)
    new = at(record("K-NEW", "# Smoother\nJacobi smoother.", title="Smoother"), "docs/memory/stability/smoother.md")
    for key, value in (("title", None), ("kind", 7), ("source_id", 7)):
        with pytest.raises(InvalidRequest):
            stage({**new, key: value})


def test_malformed_historical_metadata_fails_only_its_revision(tmp_path):
    """Finding 8 (Tree): a bad catalog row from an older build fails its revision, not start-up."""
    from test_file_provider import _ingest_req
    p, stage, repos = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    new = at(record("K-NEW", "# Smoother\nJacobi smoother for multigrid.", title="Smoother"),
             "docs/memory/stability/smoother.md")
    p.ingest(replace(_ingest_req(new), source_commit=stage(new)), g)
    s1, s2 = snap(p, g), snap(p, g, rev=2)
    p.close()
    cat = sqlite3.connect(tmp_path / "state" / "catalog.sqlite3")
    with cat:
        meta = json.loads(cat.execute("SELECT meta FROM source_revisions WHERE source_id='K-NEW'").fetchone()[0])
        cat.execute("UPDATE source_revisions SET meta=? WHERE source_id='K-NEW'", (json.dumps({**meta, "locator": None}),))
    cat.close()
    idx = sqlite3.connect(tmp_path / "state" / "index.sqlite3")
    with idx:
        for table in ("tree_revisions", "semantic_nodes", "tree_edges", "node_sources"):
            idx.execute(f"DELETE FROM {table}")
    idx.close()
    p2 = HierarchicalMemoryProvider(repos, tmp_path / "state")  # must not raise
    assert ids(p2.retrieve(ask(s1, "multigrid"), g)) == ["K-MG"]
    r = p2.retrieve(ask(s2, "multigrid"), g)
    assert r.status == UNAVAILABLE and r.fallback_reason == GENERIC
    assert any(f.startswith("tree p-alpha@2: TreeError: malformed") for f in p2.rebuild()["failed"])


def test_reranker_identity_is_pinned_in_index_version(tmp_path):
    """Finding 9: deterministic and reranking providers never share snapshots."""
    p, _, repos = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    rr = HierarchicalMemoryProvider(repos, tmp_path / "state",
                                    tree={"reranker": ("rev@1", lambda q, c: [x["id"] for x in reversed(c)])})
    assert rr.index_version == p.index_version + ":rr=rev@1"
    assert rr.retrieve(req(s, "solver", calls=1), g).status == UNAVAILABLE
    s_rr = snap(rr, g)
    assert s_rr.snapshot_id != s.snapshot_id and p.retrieve(ask(s_rr, "solver"), g).status == UNAVAILABLE
    assert rr.retrieve(req(s_rr, "solver", calls=1), g).status in (COMPLETE, PARTIAL)


def test_revision_zero_ranked_request_is_empty_complete_like_file(tmp_path):
    """Finding 10."""
    from test_contract_file import build as build_file
    out = []
    for cls_build, name in ((build_file, "file"), (build, "tree")):
        p, _, _ = cls_build({"sources": CORPUS, "links": []}, tmp_path / name)
        g = grant()
        r = p.retrieve(ask(snap(p, g, rev=0), "multigrid"), g)
        out.append((r.status, r.refs, r.fallback_reason))
    assert out[0] == out[1] == (COMPLETE, (), None)


def test_package_imports_without_the_tree_module(tmp_path):
    """Finding 14: a File-only setup works even if the tree module cannot be imported."""
    import os
    import subprocess
    import sys
    code = ("import sys; sys.modules['semantic_memory.hierarchical_provider'] = None\n"
            "from semantic_memory import FileMemoryProvider\n"
            "try:\n    from semantic_memory import HierarchicalMemoryProvider\nexcept ImportError:\n"
            "    print('lazy-ok')\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path,
                         env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert out.returncode == 0 and out.stdout.strip() == "lazy-ok", out.stderr


def test_unavailable_after_partial_work_keeps_request_counters(tmp_path, monkeypatch):
    """Finding 19: an index failure mid-beam keeps visited_nodes / beam_width_used / model_calls."""
    p, _, _ = build({"sources": CORPUS, "links": []}, tmp_path)
    g = grant()
    s = snap(p, g)
    real, n = p._match, [0]

    def flaky(rows, terms):
        n[0] += 1
        if n[0] == 2:  # after the root's children were scored, the leaf match fails
            raise sqlite3.OperationalError("disk I/O error")
        return real(rows, terms)

    monkeypatch.setattr(p, "_match", flaky)
    r = p.retrieve(req(s, "solver"), g)
    assert r.status == UNAVAILABLE and r.metrics["visited_nodes"] == 4 and r.metrics["beam_width_used"] == 3



def test_fallback_on_uncovered_merges_sources_the_beam_missed(tmp_path):
    """'multigrid' lives under stability/, 'lost' under lessons/: a width-1 beam reaches only one branch.
    fallback_on='empty' (default) keeps the beam's result; 'uncovered' merges the global lexical hits for the
    missed term and says so; a settings change is part of index_version."""
    empty, _ = scenario(tmp_path / "e", "multigrid lost", beam_width=1)
    assert len(ids(empty)) == 1 and empty.metrics["fallback"] is False
    cov, t = scenario(tmp_path / "u", "multigrid lost", beam_width=1, fallback_on="uncovered")
    assert sorted(ids(cov)) == ["E-LES", "K-MG"] and cov.status == COMPLETE
    assert cov.metrics["fallback"] is True and "merged 1 source(s)" in cov.fallback_reason
    assert t["beam_missed_terms"]
    found, _ = scenario(tmp_path / "f", "multigrid", beam_width=1, fallback_on="uncovered")
    assert ids(found) == ["K-MG"] and found.fallback_reason is None  # nothing missed: no global pass
    with pytest.raises(ValueError):
        HierarchicalMemoryProvider({}, tmp_path / "s", tree={"fallback_on": "always"})
    a = HierarchicalMemoryProvider({}, tmp_path / "a")
    b = HierarchicalMemoryProvider({}, tmp_path / "b", tree={"fallback_on": "uncovered"})
    assert a.index_version != b.index_version



def test_forbidden_source_cannot_break_the_tree_for_other_callers(tmp_path):
    """Review F1: a source whose id and title equal a sibling node's id and label used to make the sort
    compare a node with a string (TypeError), turning ranked retrieval UNAVAILABLE for every caller,
    including callers that cannot see that source. A legacy non-string title does the same."""
    sub_id = hp._nid((("kind", "knowledge"), ("dir", "docs"), ("dir", "a"), ("dir", "sub")))
    base = [at(record("A1", "# alpha\nalpha notes", title="alpha"), "docs/a/a1.md"),
            at(record("A2", "# beta\nbeta notes", title="beta"), "docs/a/sub/a2.md")]
    clash = at(record(sub_id, "# x\nsecret", title="sub", destinations=("claude",)), f"docs/a/{sub_id}.md")
    p, _, _ = build({"sources": base + [clash], "links": []}, tmp_path, tree={})
    g = grant()  # destination "local": cannot see the clashing (claude-only) source
    r = p.retrieve(ask(snap(p, g), "alpha"), g)
    assert r.status != RetrievalStatus.UNAVAILABLE and ids(r) == ["A1"]


def test_unmatched_branch_left_out_is_partial_not_complete(tmp_path):
    """Review F2: a branch whose only match is a body word outside its descriptor (titles, headings, top
    keywords) is skipped; the result must say PARTIAL. File finds both sources."""
    filler = " ".join(f"w{i} w{i}" for i in range(10))
    corpus = [at(record("A1", "# alpha\nalpha", title="alpha"), "docs/a/a1.md"),
              at(record("B1", f"# other\n{filler} alpha once", title="other"), "docs/b/b1.md")]
    p, _, _ = build({"sources": corpus, "links": []}, tmp_path, tree={})
    g = grant()
    r = p.retrieve(ask(snap(p, g), "alpha"), g)
    assert ids(r) == ["A1"] and r.status == PARTIAL
    assert any("did not match" in n for n in r.coverage_notes)
