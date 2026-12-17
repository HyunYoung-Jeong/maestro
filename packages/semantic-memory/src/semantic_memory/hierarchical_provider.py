"""HierarchicalMemoryProvider (M2, ADR-0012): the File provider with tree-routed ranking.

Everything except ranking is File's (catalog, snapshots, writes, grants, required refs, budget,
BLOCKED/UNAVAILABLE, conflict notes). The tree is a derived index in ``index.sqlite3``:

- ``tree_revisions`` / ``semantic_nodes`` / ``tree_edges`` / ``node_sources``, keyed by an index
  revision = hash(project, local revision, source manifest, ``index_version``). One tree per
  published local revision, built on seed/publish, at start-up for revisions that lack one, and
  by ``rebuild()``. It is validated (``validate_tree``) before it is written. On read the canonical
  tree is rebuilt from the snapshot's catalog metadata and the stored one must match it exactly, so
  stored rows never decide what a request sees; a mismatch is a generic ``unavailable``.
- Layout: root -> kind -> locator directories -> keyword splits (members sorted by keyword and cut
  into at most ``max_children`` ranges). Single-child chains are collapsed. Sources are members of
  their directory node, exactly once.

Per request (T3) the canonical tree is pruned to the permitted, active, in-scope corpus and re-shaped
with the same rules, so the view equals the tree built from that corpus alone: forbidden sources
change no node, descriptor, score, count or trace entry. Node descriptors (label, titles, headings,
top body keywords of permitted descendants) are ranked with File's term matching (T4).
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from math import ceil
from typing import Callable

from .file_provider import FileMemoryProvider, _hash_json

TREE_DEFAULTS = {"beam_width": 3, "max_depth": 6, "max_children": 8, "max_visited": 64, "fallback": True, "fallback_on": "empty",
                 "reranker": None}
_RERANKER_ID = re.compile(r"[\w.@-]{1,64}")
_UNAVAILABLE = "tree index is missing or invalid; run rebuild()"  # callers never see details (MEM-03)
_TREE = """
CREATE TABLE IF NOT EXISTS tree_revisions(index_revision TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  local_revision INTEGER NOT NULL, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS semantic_nodes(index_revision TEXT NOT NULL, node_id TEXT NOT NULL,
  node_kind TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY(index_revision, node_id));
CREATE TABLE IF NOT EXISTS tree_edges(index_revision TEXT NOT NULL, parent_id TEXT NOT NULL,
  child_id TEXT NOT NULL, PRIMARY KEY(index_revision, parent_id, child_id));
CREATE TABLE IF NOT EXISTS node_sources(index_revision TEXT NOT NULL, node_id TEXT NOT NULL,
  source_id TEXT NOT NULL, PRIMARY KEY(index_revision, node_id, source_id));
"""


class TreeError(ValueError):
    """The tree violates an invariant (MEM-13)."""


class _Node:
    __slots__ = ("id", "kind", "label", "kids", "members")

    def __init__(self, node_id, kind, label):
        self.id, self.kind, self.label, self.kids, self.members = node_id, kind, label, [], []


def _nid(path) -> str:
    return "N-" + _hash_json(list(path))[:12]


def _shape(node: _Node, titles: dict[str, str], max_children: int, root: bool = True) -> _Node | None:
    """Prune empty nodes, collapse single-child chains, split nodes over ``max_children``.
    Depends only on ``node``'s own subtree, so shaping a pruned tree == building from the subset."""
    kids = [k for k in (_shape(k, titles, max_children, False) for k in node.kids) if k is not None]
    members = sorted(node.members)
    if not kids and not members:
        return None
    if not root and len(kids) == 1 and not members:
        return kids[0]
    # the 0/1 tag keeps a node and a source with the same label and id from being compared (TypeError);
    # str() keeps a legacy non-string title from breaking the build for every caller
    items = sorted([(str(k.label).lower(), 0, k.id, k) for k in kids]
                   + [(str(titles[s]).lower(), 1, s, s) for s in members])
    items = [(label, ident, obj) for label, _, ident, obj in items]
    node.kids, node.members = _split(node.id, items, max_children, 0)
    return node


def _split(parent_id: str, items: list, max_children: int, level: int):
    # ponytail: keyword split = alphabetical ranges of labels/titles; topical clustering of
    # descriptor terms is the upgrade if routing quality needs it
    if len(items) <= max_children:
        groups = [[it] for it in items]
    else:
        size = ceil(len(items) / max_children)
        groups = [items[i:i + size] for i in range(0, len(items), size)]
    kids, members = [], []
    for g in groups:
        if len(g) == 1:
            (kids if isinstance(g[0][2], _Node) else members).append(g[0][2])
            continue
        node = _Node(_nid([parent_id, "split", level, g[0][1], g[-1][1]]), "split", f"{g[0][0]} .. {g[-1][0]}")
        node.kids, node.members = _split(node.id, g, max_children, level + 1)
        kids.append(node)
    return kids, members


def build_tree(state: dict[str, dict], max_children: int) -> _Node:
    """Deterministic tree over ``state`` (source_id -> record)."""
    # ponytail: one primary membership per source; spec 7.1 aliases (one source under several
    # nodes) are not modelled, so validate_tree rejects them
    root = _Node(_nid([]), "root", "")
    nodes = {(): root}
    for sid, rec in sorted(state.items()):
        path: tuple = ()
        for part in [("kind", rec["kind"])] + [("dir", d) for d in rec["locator"].split("/")[:-1]]:
            parent, path = nodes[path], path + (part,)
            if path not in nodes:
                nodes[path] = _Node(_nid(path), part[0], part[1])
                parent.kids.append(nodes[path])
        nodes[path].members.append(sid)
    return _shape(root, {s: r["title"] for s, r in state.items()}, max_children) or root


def _flatten(node: _Node):
    """-> nodes {id: (kind, label)}, edges [(parent, child)], members [(node, source)]."""
    nodes, edges, members, stack = {}, [], [], [node]
    while stack:
        n = stack.pop()
        nodes[n.id] = (n.kind, n.label)
        members += [(n.id, s) for s in n.members]
        for k in n.kids:
            edges.append((n.id, k.id))
            stack.append(k)
    return nodes, sorted(edges), sorted(members)


def _digest(nodes: dict, edges: list, members: list) -> str:
    return _hash_json([sorted(nodes.items()), [list(e) for e in edges], [list(m) for m in members]])


def validate_tree(nodes: dict[str, tuple], edges: list, members: list, source_ids) -> str:
    """Raise TreeError unless: one root, no dangling refs, one primary parent per node, acyclic,
    every source a member of exactly one node. Returns the root id."""
    parent = {}
    for p, c in edges:
        if p not in nodes or c not in nodes:
            raise TreeError(f"dangling edge {p} -> {c}")
        if c in parent:
            raise TreeError(f"node {c} has two parents")
        parent[c] = p
    roots = [n for n in nodes if n not in parent]
    if len(roots) != 1 or nodes[roots[0]][0] != "root":
        raise TreeError(f"expected one root, found {len(roots)}")
    for n in nodes:
        seen = {n}
        while n in parent:
            n = parent[n]
            if n in seen:
                raise TreeError(f"cycle through node {n}")
            seen.add(n)
    count = Counter(s for _, s in members)
    for node_id, s in members:
        if node_id not in nodes:
            raise TreeError(f"source {s} is a member of unknown node {node_id}")
        if s not in source_ids:
            raise TreeError(f"dangling source {s}")
        if count[s] > 1:
            raise TreeError(f"source {s} is a member of {count[s]} nodes")
    if missing := set(source_ids) - set(count):
        raise TreeError(f"{len(missing)} source(s) not reachable")
    return roots[0]


def _keywords(text: str, k: int = 8) -> list[str]:
    counts = Counter(re.findall(r"\w{2,}", text.lower()))
    return [w for w, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]


class HierarchicalMemoryProvider(FileMemoryProvider):
    provider_id = "tree"
    provider_version = "0.1.0"
    _metric_defaults = {"visited_nodes": 0, "beam_width_used": 0, "fallback": False}

    def __init__(self, repos, state_dir, *, tree: dict | None = None, **kwargs):
        cfg = {**TREE_DEFAULTS, **(tree or {})}
        if unknown := sorted(set(cfg) - set(TREE_DEFAULTS)):
            raise ValueError(f"unknown tree settings {unknown}")
        for key, low in (("beam_width", 1), ("max_depth", 1), ("max_children", 2), ("max_visited", 1)):
            if not isinstance(cfg[key], int) or isinstance(cfg[key], bool) or cfg[key] < low:
                raise ValueError(f"tree.{key} must be an int >= {low}")
        if not isinstance(cfg["fallback"], bool):
            raise ValueError("tree.fallback must be a bool")
        if cfg["fallback_on"] not in ("empty", "uncovered"):
            raise ValueError("tree.fallback_on must be 'empty' or 'uncovered'")
        # a reranker changes results, so its stable id is part of index_version (snapshot pinning)
        rr = cfg["reranker"]
        if rr is not None and not (isinstance(rr, tuple) and len(rr) == 2 and isinstance(rr[0], str)
                                   and _RERANKER_ID.fullmatch(rr[0]) and callable(rr[1])):
            raise ValueError("tree.reranker must be (id, callable) with a stable id such as 'name@1'")
        super().__init__(repos, state_dir, **kwargs)
        self.beam_width, self.max_depth, self.max_children, self.max_visited, self.fallback = (
            cfg[k] for k in ("beam_width", "max_depth", "max_children", "max_visited", "fallback"))
        self.reranker: Callable | None = rr[1] if rr else None
        # "empty": global lexical ranking only when the beam finds nothing (ADR-0012 T4);
        # "uncovered": also when some query term matched no source on the beam (results are merged)
        self.fallback_on = cfg["fallback_on"]
        self.index_version += (f":tree1:w{self.beam_width}:d{self.max_depth}:c{self.max_children}"
                               f":v{self.max_visited}:f{int(self.fallback)}"
                               + (":fu" if self.fallback_on == "uncovered" else "") + (f":rr={rr[0]}" if rr else ""))
        self._dirty: set[str] = set()
        for (pid,) in self._db.execute("SELECT project_id FROM projects ORDER BY project_id").fetchall():
            self._build_trees_quietly(pid)  # e.g. a project seeded by the File provider

    # -- the derived tree index --------------------------------------------------------
    def _index(self) -> sqlite3.Connection:
        conn = super()._index()
        conn.executescript(_TREE)
        return conn

    def _index_revision(self, project_id: str, local_revision: int, manifest_hash: str) -> str:
        return "ir-" + _hash_json([project_id, local_revision, manifest_hash, self.index_version])[:16]

    def _canonical(self, state: dict[str, dict]):
        """The tree of ``state`` (authoritative catalog metadata) -> (root, nodes, edges, members).
        TreeError if it violates an invariant or the metadata is malformed (e.g. historical rows)."""
        try:
            root = build_tree(state, self.max_children)
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise TreeError(f"malformed source metadata ({type(e).__name__})") from None
        nodes, edges, members = _flatten(root)
        validate_tree(nodes, edges, members, set(state))
        return root, nodes, edges, members

    def _build_trees(self, project_id: str) -> tuple[int, list[str]]:
        """Build, validate and write the tree of every local revision that has none.
        A revision that cannot be built is skipped (it stays unavailable). -> (built, failures)."""
        # ponytail: one full tree per local revision (no incremental update or ancestor-only
        # invalidation, spec 7.2); fine while trees are cheap metadata builds
        built, failed = 0, []
        conn = self._index()
        try:
            for rev in range(1, self._local_revision(project_id) + 1):
                state = self._state(project_id, rev)
                # same manifest hash as the snapshot of this revision
                manifest = _hash_json(sorted((r["source_id"], r["revision"], r["sha256"]) for r in state.values()))
                ir = self._index_revision(project_id, rev, manifest)
                if conn.execute("SELECT 1 FROM tree_revisions WHERE index_revision=?", (ir,)).fetchone():
                    continue
                try:
                    _, nodes, edges, members = self._canonical(state)
                except TreeError as e:
                    failed.append(f"tree {project_id}@{rev}: TreeError: {e}")
                    continue
                with conn:
                    conn.executemany("INSERT INTO semantic_nodes VALUES (?,?,?,?)",
                                     [(ir, n, k, lbl) for n, (k, lbl) in sorted(nodes.items())])
                    conn.executemany("INSERT INTO tree_edges VALUES (?,?,?)", [(ir, *e) for e in edges])
                    conn.executemany("INSERT INTO node_sources VALUES (?,?,?)", [(ir, *m) for m in members])
                    conn.execute("INSERT INTO tree_revisions VALUES (?,?,?,?)",
                                 (ir, project_id, rev, _digest(nodes, edges, members)))
                built += 1
        finally:
            conn.close()
        return built, failed

    def _build_trees_quietly(self, project_id: str) -> None:
        try:
            self._build_trees(project_id)
        except sqlite3.Error:
            pass  # the tree stays missing -> ranked retrieval is unavailable until rebuild() (F2)

    def _publish(self, project_id, local_revision, loaded) -> None:
        super()._publish(project_id, local_revision, loaded)
        self._dirty.add(project_id)

    def _index_sources(self, items) -> None:
        super()._index_sources(items)
        for pid in sorted(self._dirty):
            self._build_trees_quietly(pid)
        self._dirty.clear()

    def rebuild(self) -> dict:
        """Privileged: the report carries the detailed tree errors that retrieval never shows."""
        report = super().rebuild()
        report["trees"] = 0
        for (pid,) in self._db.execute("SELECT project_id FROM projects ORDER BY project_id").fetchall():
            try:
                built, failed = self._build_trees(pid)
            except sqlite3.Error as e:
                built, failed = 0, [f"tree {pid}: {type(e).__name__}: {e}"]
            report["trees"] += built
            report["failed"] += failed
        return report

    def _load_tree(self, snap) -> _Node:
        """The canonical tree of the snapshot, rebuilt from its authoritative metadata. The stored
        tree only proves the derived index exists and matches it exactly; LookupError (generic) if not."""
        # ponytail: the canonical tree is rebuilt per request, O(sources); cache per index
        # revision if this gets slow
        _, state = self._snapshot(snap.snapshot_id, snap.project_id)
        try:
            root, nodes, edges, members = self._canonical(state)
        except TreeError:
            raise LookupError(_UNAVAILABLE) from None
        if not state:
            return root  # revision 0: the canonical empty tree, nothing to store or check
        ir = self._index_revision(snap.project_id, snap.local_revision, snap.source_manifest_hash)
        conn = self._index()
        try:
            row = conn.execute("SELECT digest FROM tree_revisions WHERE index_revision=?", (ir,)).fetchone()
            got = [conn.execute(q, (ir,)).fetchall() for q in (
                "SELECT node_id, node_kind, label FROM semantic_nodes WHERE index_revision=?",
                "SELECT parent_id, child_id FROM tree_edges WHERE index_revision=?",
                "SELECT node_id, source_id FROM node_sources WHERE index_revision=?")]
        finally:
            conn.close()
        want = [[(n, k, lbl) for n, (k, lbl) in nodes.items()], edges, members]
        # set comparison: malformed rows (NULL, blobs, numbers) simply do not match, never raise
        if row is None or row[0] != _digest(nodes, edges, members) or any(
                len(g) != len(w) or set(g) != set(w) for g, w in zip(got, want)):
            raise LookupError(_UNAVAILABLE)
        return root

    def _view(self, root: _Node, corpus: dict[str, dict]) -> _Node | None:
        """Permitted view: drop split nodes (re-split below), keep only corpus members, re-shape."""
        # ponytail: the view and its descriptors are rebuilt per request, O(corpus), like File's
        # per-request FTS (ADR-0004 F3); cache per (index revision, grant) if this gets slow
        def logical(node):
            view = _Node(node.id, node.kind, node.label)
            stack = list(node.kids)
            view.members = [s for s in node.members if s in corpus]
            while stack:
                k = stack.pop()
                if k.kind == "split":
                    stack += k.kids
                    view.members += [s for s in k.members if s in corpus]
                else:
                    view.kids.append(logical(k))
            return view

        return _shape(logical(root), {s: r["title"] for s, r in corpus.items()}, self.max_children)

    # -- ranking (T4/T5) ---------------------------------------------------------------
    def _rank(self, request, snap, corpus, terms):
        rows = self._chunks(request.project_id, corpus)  # File's staleness check first
        root = self._view(self._load_tree(snap), corpus)  # None: nothing permitted, nothing to search
        # one visit limit for all beam attempts. 0 visits nothing: the global fallback (if on)
        # still runs, as it visits no node; otherwise the result is PARTIAL with a note
        limit = max(0, min(request.budget.max_nodes, self.max_visited))
        desc = self._descriptors(root, rows)
        notes: list[str] = []
        calls = [0]
        seen = {root.id} if root is not None and limit else set()
        width, attempts = self.beam_width, 0

        def rerank(order):
            budget = request.budget.max_model_calls
            if self.reranker is None or calls[0] >= budget or len(order) < 2:
                return order
            calls[0] += 1
            cands = [{"id": n.id, "title": n.label, "descriptor": "\n".join(desc[n.id][2:])} for n in order]
            try:
                got = self.reranker(request.query, cands)
                by_id = {n.id: n for n in order}
                if (not isinstance(got, (list, tuple)) or len(set(got)) != len(got)
                        or not all(isinstance(i, str) and i in by_id for i in got)):
                    raise TypeError("reranker must return distinct candidate ids")
            except Exception as e:  # noqa: BLE001 - any reranker failure keeps the lexical order
                notes.append(f"reranker failed ({type(e).__name__}); deterministic order kept")
                return order
            return [by_id[i] for i in got] + [n for n in order if n.id not in set(got)]

        def metrics(fallback):
            return {"visited_nodes": len(seen), "beam_width_used": width, "fallback": fallback,
                    "model_calls": calls[0]}

        try:
            hits, leaf_notes, trace, path = {}, [], {"tokenizers": {}, "missed_terms": []}, []
            pruned = deep = excluded = False
            capped = root is not None and not limit
            while root is not None and limit:
                attempts += 1
                sources, path, pruned, capped, deep, excluded = self._beam(
                    root, desc, terms, width, width > self.beam_width, seen, limit, rerank)
                keep = set(sources)
                hits, leaf_notes, trace = self._match([r for r in rows if r[0] in keep], terms)
                if hits or capped or not excluded:
                    break
                width *= 2
                notes.append(f"tree: no source on the beam matched the query; beam widened to {width}")
            fallback = None
            if not hits and root is not None and self.fallback:
                hits, leaf_notes, trace = self._match(rows, terms)
                fallback = f"tree beam found no matching source after {attempts} attempt(s); used global lexical ranking"
                notes.append(fallback)
            elif not hits and root is not None:
                notes.append("tree: beam found no matching source; fallback is off")
            elif (hits and root is not None and self.fallback and self.fallback_on == "uncovered"
                  and trace.get("missed_terms")):
                g_hits, g_notes, g_trace = self._match(rows, terms)
                new = sorted(set(g_hits) - set(hits))
                for sid in new:
                    hits[sid] = g_hits[sid]
                fallback = (f"tree beam missed terms {trace['missed_terms']}; merged {len(new)} source(s) "
                            "from global lexical ranking")
                notes.append(fallback)
                trace = {**g_trace, "beam_missed_terms": trace["missed_terms"]}
        except (sqlite3.Error, LookupError) as e:
            e.metrics = metrics(False)  # request-scoped work survives an UNAVAILABLE result
            raise
        # truncated and not rescued by the (complete) global fallback -> PARTIAL, also with zero hits
        # descriptors hold only titles, headings and top keywords, so a branch left out of the beam may
        # still hold a match: any branch not searched (and no complete global pass) -> PARTIAL
        partial = fallback is None and (pruned or excluded or capped or deep)
        if partial and pruned:
            notes.append("tree: ambiguous query: matching branches outside the beam were not searched")
        elif partial and excluded:
            notes.append("tree: branches whose descriptors did not match the query were not searched")
        if partial and capped:
            notes.append(f"tree: visit limit {limit} (budget.max_nodes, max_visited={self.max_visited}) "
                         "reached before the search finished")
        if partial and deep:
            notes.append(f"tree: max_depth={self.max_depth} reached; deeper nodes were not searched")
        extra = {"fallback_reason": fallback, "partial": partial, "metrics": metrics(fallback is not None)}
        trace = {**trace, "path": path, "beam_attempts": attempts}
        ranked = self._order(hits, corpus)
        return ranked, (lambda rec: hits.get(rec["source_id"], {}).get("score", 0.0)), notes + leaf_notes, trace, extra

    def _descriptors(self, root: _Node | None, rows: list[tuple]) -> dict[str, tuple]:
        """node_id -> FTS row (id, id, label + titles, headings, keywords) over permitted descendants."""
        per_source: dict[str, list] = {}
        for sid, _, title, heading, body in rows:
            d = per_source.setdefault(sid, [title, [], []])
            d[1].append(heading)
            d[2].append(body)
        info = {s: (t, " ".join(h for h in hs if h), " ".join(_keywords("\n".join(bs))))
                for s, (t, hs, bs) in per_source.items()}
        out: dict[str, tuple] = {}

        def walk(node) -> list[str]:
            sids = list(node.members)
            for k in node.kids:
                sids += walk(k)
            out[node.id] = (node.id, node.id, "\n".join([node.label] + [info[s][0] for s in sids if s in info]),
                            "\n".join(info[s][1] for s in sids if s in info),
                            "\n".join(info[s][2] for s in sids if s in info))
            return sids

        if root is not None:
            walk(root)
        return out

    def _beam(self, root, desc, terms, width, zero_fill, seen, limit, rerank):
        """One root-to-leaf pass. Returns (sources, path, pruned, capped, deep, excluded): ``pruned`` =
        a matching child was left out, ``capped`` = the visit limit cut a level, ``deep`` = max_depth
        stopped the descent, ``excluded`` = a wider beam could have taken more children."""
        frontier, sources, path = [root], [], []
        pruned = capped = deep = excluded = False
        for depth in range(self.max_depth + 1):
            for n in frontier:
                sources += n.members
            kids = [k for n in frontier for k in n.kids]
            if not kids:
                break
            if depth == self.max_depth:
                deep = True
                break
            room = limit - len(seen)
            new = [k.id for k in kids if k.id not in seen]
            if len(new) > room:
                allowed = set(new[:max(room, 0)])
                kids = [k for k in kids if k.id in seen or k.id in allowed]
                capped = True
            seen.update(k.id for k in kids)
            if not kids:
                break
            hits = self._match([desc[k.id] for k in kids], terms)[0]
            score = {k.id: hits[k.id]["score"] if k.id in hits else 0.0 for k in kids}
            order = rerank(sorted(kids, key=lambda k: (-score[k.id], k.id)))
            pool = order if zero_fill else [k for k in order if score[k.id] > 0]
            chosen = pool[:width]
            pruned |= any(score[k.id] > 0 for k in pool[width:])
            excluded |= len(chosen) < len(order)
            path.append([[k.id, score[k.id]] for k in chosen])
            frontier = chosen
            if not frontier:
                break
        return list(dict.fromkeys(sources)), path, pruned, capped, deep, excluded
