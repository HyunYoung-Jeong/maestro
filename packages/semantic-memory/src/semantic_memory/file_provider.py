"""FileMemoryProvider (M1): Git-backed sources, SQLite catalog, FTS5 retrieval.

Storage under ``state_dir``:

- ``catalog.sqlite3`` (authoritative, never rebuilt): project local revisions,
  source revision metadata (no content) with the Git commit holding the bytes,
  explicit/derived links, staged revisions, snapshots + their source manifests,
  proposals, write receipts, retrieval traces.
- ``index.sqlite3`` (derived): section chunks of every catalogued source
  revision. ``rebuild()`` drops it and re-reads every revision from Git.

Retrieval (spec §6): exact required refs first, then the grant prefilter, then
FTS5 over a per-request in-memory FTS table built ONLY from permitted chunks
(so bm25 statistics, counts and traces never see forbidden sources), then
trust/supersedes ordering, then dedup per source and budget.

Observable semantics follow ``memory_interface.fake.FakeMemoryProvider``.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from memory_interface import (
    API_VERSION,
    AccessDenied,
    AccessGrant,
    CommitRequest,
    ContextLevel,
    IngestRequest,
    InvalidRequest,
    ProposalReceipt,
    ProposalRequest,
    Ref,
    RelatedRequest,
    RetrievalRequest,
    RetrievalResult,
    RetrievalStatus,
    Snapshot,
    SnapshotNotFound,
    SnapshotRequest,
    Trust,
    WriteReceipt,
    WriteStatus,
)

from .git_source import GitSourceError, check_locator, read_verified

META_KEYS = ("source_id", "project_id", "revision", "kind", "title", "locator", "sha256",
             "trust", "scope", "allowed_destinations", "status")
TOKENIZERS = ("unicode61", "trigram")
TRUST_RANK = {t.value: i for i, t in enumerate(Trust)}  # enum order: verified first

_CATALOG = """
CREATE TABLE IF NOT EXISTS projects(project_id TEXT PRIMARY KEY, local_revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS source_revisions(project_id TEXT, source_id TEXT, revision INTEGER,
  local_revision INTEGER NOT NULL, commit_sha TEXT NOT NULL, meta TEXT NOT NULL,
  PRIMARY KEY(project_id, source_id, revision));
CREATE TABLE IF NOT EXISTS links(project_id TEXT, src TEXT, src_revision INTEGER, dst TEXT,
  origin TEXT NOT NULL, PRIMARY KEY(project_id, src, src_revision, dst));
CREATE TABLE IF NOT EXISTS staged(project_id TEXT, source_id TEXT, revision INTEGER,
  commit_sha TEXT NOT NULL, meta TEXT NOT NULL, PRIMARY KEY(project_id, source_id, revision));
CREATE TABLE IF NOT EXISTS snapshots(snapshot_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshot_sources(snapshot_id TEXT, source_id TEXT, revision INTEGER,
  sha256 TEXT NOT NULL, commit_sha TEXT NOT NULL, PRIMARY KEY(snapshot_id, source_id));
CREATE TABLE IF NOT EXISTS proposals(project_id TEXT, proposal_id TEXT, request TEXT NOT NULL,
  committed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project_id, proposal_id));
CREATE TABLE IF NOT EXISTS write_receipts(project_id TEXT, kind TEXT, key TEXT, payload_hash TEXT NOT NULL,
  receipt TEXT NOT NULL, PRIMARY KEY(project_id, kind, key));
CREATE TABLE IF NOT EXISTS retrieval_traces(trace_ref TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  grant_hash TEXT NOT NULL, data TEXT NOT NULL);
"""
_INDEX = """
CREATE TABLE IF NOT EXISTS indexed_sources(project_id TEXT, source_id TEXT, revision INTEGER,
  sha256 TEXT NOT NULL, chunks_digest TEXT NOT NULL, PRIMARY KEY(project_id, source_id, revision));
CREATE TABLE IF NOT EXISTS chunks(project_id TEXT, source_id TEXT, revision INTEGER, n INTEGER,
  anchor TEXT NOT NULL, title TEXT NOT NULL, heading TEXT NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY(project_id, source_id, revision, n));
"""


def _hash_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _slug(heading: str) -> str:
    return re.sub(r"[^\w]+", "-", heading.lower()).strip("-")


def sections(text: str) -> list[tuple[str, str]]:
    """Split Markdown into (heading, body) sections at ATX headings."""
    # ponytail: '#' lines inside code fences also split; parse fences if it matters
    out, heading, buf = [], "", []
    for line in text.splitlines():
        if re.match(r"#{1,6}\s", line):
            if heading or "".join(buf).strip():
                out.append((heading, "\n".join(buf)))
            heading, buf = line.lstrip("#").strip(), []
        else:
            buf.append(line)
    out.append((heading, "\n".join(buf)))
    return [s for s in out if s[0] or s[1].strip()] or [("", "")]


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class FileMemoryProvider:
    api_version = API_VERSION
    provider_id = "file"
    provider_version = "0.1.0"
    _metric_defaults: dict = {}  # extra metric keys a subclass always reports

    def __init__(self, repos: Mapping[str, str | Path], state_dir: str | Path, *,
                 tokenizers: Iterable[str] = TOKENIZERS, short_term_prefix: bool = True,
                 now: Callable[[], datetime] | None = None):
        self._repos = {pid: Path(p) for pid, p in repos.items()}
        self._dir = Path(state_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.tokenizers = tuple(tokenizers)
        if not self.tokenizers or not set(self.tokenizers) <= set(TOKENIZERS):
            raise ValueError(f"tokenizers must be a non-empty subset of {TOKENIZERS}")
        self.short_term_prefix = short_term_prefix and "unicode61" in self.tokenizers
        self.index_version = "fts5-1:" + "+".join(self.tokenizers) + (":prefix2" if self.short_term_prefix else "")
        self._now = now or (lambda: datetime.now(timezone.utc))
        # autocommit mode; every multi-statement change runs in _tx() (BEGIN IMMEDIATE)
        self._db = sqlite3.connect(self._dir / "catalog.sqlite3", timeout=30, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_CATALOG)

    @property
    def index_path(self) -> Path:
        return self._dir / "index.sqlite3"

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self):
        """One write transaction; the lock is taken up front so check-then-write is atomic
        across provider instances sharing ``state_dir``."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # -- index (derived) ------------------------------------------------------
    def _index(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.index_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_INDEX)
        return conn

    def _write_index(self, items: list[tuple[str, dict, str]]) -> int:
        """Write chunks + a per-source chunk digest in one transaction; raises sqlite3.Error."""
        conn = self._index()
        try:
            with conn:
                for project_id, meta, text in items:
                    key = (project_id, meta["source_id"], meta["revision"])
                    conn.execute("DELETE FROM chunks WHERE project_id=? AND source_id=? AND revision=?", key)
                    rows = []
                    for n, (heading, body) in enumerate(sections(text)):
                        anchor = meta["locator"] + ("#" + _slug(heading) if heading else "")
                        rows.append([n, anchor, meta["title"], heading, body])
                    conn.executemany("INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?)", [(*key, *r) for r in rows])
                    conn.execute("INSERT OR REPLACE INTO indexed_sources VALUES (?,?,?,?,?)",
                                 (*key, meta["sha256"], _hash_json(rows)))
        finally:
            conn.close()
        return len(items)

    def _index_sources(self, items: list[tuple[str, dict, str]]) -> None:
        """After a catalog write: a failure leaves the index stale, which retrieval reports as unavailable."""
        try:
            self._write_index(items)
        except sqlite3.Error:
            pass

    def rebuild(self) -> dict:
        """Drop the derived index and re-read every catalogued revision from Git (MEM-09)."""
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.index_path) + suffix).unlink(missing_ok=True)
        items, failed = [], []
        for project_id, commit, meta_json in self._db.execute(
                "SELECT project_id, commit_sha, meta FROM source_revisions ORDER BY project_id, source_id, revision"):
            meta = json.loads(meta_json)
            try:
                _, data = read_verified(self._repo(project_id), commit, meta["locator"], meta["sha256"])
            except GitSourceError as e:
                failed.append(f"{project_id}/{meta['source_id']}@{meta['revision']}: {e}")
                continue
            items.append((project_id, meta, data.decode("utf-8", "replace")))
        try:
            indexed = self._write_index(items)
        except sqlite3.Error as e:
            indexed = 0
            failed.append(f"index write failed: {type(e).__name__}: {e}")
        return {"indexed": indexed, "failed": failed}

    # -- catalog ----------------------------------------------------------------
    def _repo(self, project_id: str) -> Path:
        if project_id not in self._repos:
            raise GitSourceError("no repository configured for project")
        return self._repos[project_id]

    def _local_revision(self, project_id: str) -> int:
        row = self._db.execute("SELECT local_revision FROM projects WHERE project_id=?", (project_id,)).fetchone()
        return row[0] if row else 0

    def _state(self, project_id: str, local_revision: int) -> dict[str, dict]:
        rows = self._db.execute(
            "SELECT s.meta, s.commit_sha FROM source_revisions s WHERE s.project_id=? AND s.local_revision<=? "
            "AND s.revision=(SELECT max(revision) FROM source_revisions WHERE project_id=s.project_id "
            "AND source_id=s.source_id AND local_revision<=?)", (project_id, local_revision, local_revision))
        state = {}
        for meta_json, commit in rows:
            meta = json.loads(meta_json)
            meta["commit"] = commit
            state[meta["source_id"]] = meta
        return state

    @staticmethod
    def _check_meta(record: dict) -> dict:
        missing = [k for k in META_KEYS if k not in record]
        if missing:
            raise InvalidRequest(f"source record {record.get('source_id')!r}: missing {missing}")
        Trust(record["trust"])
        if bad := [k for k in ("source_id", "kind", "title", "locator") if not isinstance(record[k], str)]:
            raise InvalidRequest(f"source record {record['source_id']!r}: {bad} must be strings")
        meta = {k: v for k, v in record.items() if k not in ("content", "commit")}
        meta.setdefault("supersedes", None)
        links = meta.setdefault("links", [])
        if not isinstance(links, list) or not all(isinstance(x, str) for x in links):
            raise InvalidRequest(f"source record {meta['source_id']!r}: links must be a list of source_ids")
        try:
            check_locator(meta["locator"])
        except GitSourceError as e:
            raise InvalidRequest(f"source record {meta['source_id']!r}: {e}") from None
        return json.loads(json.dumps(meta))

    def _read(self, project_id: str, commit: str, meta: dict) -> tuple[str, str]:
        full, data = read_verified(self._repo(project_id), commit, meta["locator"], meta["sha256"])
        return full, data.decode("utf-8", "replace")

    def seed(self, project_id: str, commit: str, records: Iterable[dict],
             links: Iterable[tuple[str, str]] = ()) -> int:
        """Trusted bootstrap (runtime only, no grant): load a project's first catalog as
        local revision 1. Bytes are verified at ``commit``. Records may come from
        ``catalog_from_docs``; a missing ``project_id`` is filled in."""
        if self._local_revision(project_id) != 0:
            raise InvalidRequest("project already seeded")
        loaded = []
        for raw in records:
            meta = self._check_meta({"project_id": project_id, **raw})
            if meta["project_id"] != project_id:
                raise InvalidRequest(f"source record {meta['source_id']!r}: project_id mismatch")
            try:
                full, text = self._read(project_id, commit, meta)
            except GitSourceError as e:
                raise InvalidRequest(f"source record {meta['source_id']!r}: {e}") from None
            meta["chars"] = len(text)
            loaded.append((meta, full, text))
        explicit: dict[str, list[str]] = {}
        for src, dst in links:
            explicit.setdefault(src, []).append(dst)
        if set(explicit) - {m["source_id"] for m, _, _ in loaded}:
            raise InvalidRequest("link from a source that is not being seeded")
        for meta, _, _ in loaded:
            meta["links"] = list(dict.fromkeys(meta["links"] + explicit.get(meta["source_id"], [])))
        with self._tx():
            if self._local_revision(project_id) != 0:
                raise InvalidRequest("project already seeded")
            self._publish(project_id, 1, loaded)
        self._index_sources([(project_id, m, t) for m, _, t in loaded])
        return 1

    def stage(self, record: dict, commit: str) -> str:
        """Not part of the protocol: register metadata for a new source revision whose bytes
        are committed at ``commit`` (the runtime outbox step), WITHOUT ingesting it.
        Returns the resolved commit SHA to pass as ``IngestRequest.source_commit``."""
        meta = self._check_meta(record)
        try:
            full, text = self._read(meta["project_id"], commit, meta)
        except GitSourceError as e:
            raise InvalidRequest(f"source record {meta['source_id']!r}: {e}") from None
        meta["chars"] = len(text)
        with self._tx():
            self._db.execute("INSERT OR REPLACE INTO staged VALUES (?,?,?,?,?)",
                             (meta["project_id"], meta["source_id"], meta["revision"], full,
                              json.dumps(meta, ensure_ascii=False)))
        return full

    def _publish(self, project_id: str, local_revision: int, loaded: list[tuple[dict, str, str]]) -> None:
        """Inside a catalog transaction: add source revisions as ``local_revision``. Links belong to
        the source revision that declares (``links``) or contains (Markdown) them, so a later
        revision never inherits an older revision's links."""
        for meta, commit, _ in loaded:
            self._db.execute("INSERT INTO source_revisions VALUES (?,?,?,?,?,?)",
                             (project_id, meta["source_id"], meta["revision"], local_revision, commit,
                              json.dumps(meta, ensure_ascii=False)))
        self._db.execute("INSERT OR REPLACE INTO projects VALUES (?,?)", (project_id, local_revision))
        state = self._state(project_id, local_revision)
        for meta, _, text in loaded:
            for origin, dsts in (("explicit", meta["links"]), ("derived", _derive_links(meta, text, state))):
                for dst in dsts:
                    self._db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?,?)",
                                     (project_id, meta["source_id"], meta["revision"], dst, origin))

    # -- grant / visibility -------------------------------------------------------
    def _check(self, grant: AccessGrant, project_id: str, action: str, scope=None, level=None) -> None:
        if not isinstance(grant, AccessGrant):
            raise AccessDenied("no valid grant")
        try:
            expires = datetime.fromisoformat(grant.expires_at)
        except ValueError:
            raise AccessDenied("grant expires_at is not ISO 8601") from None
        if expires.tzinfo is None or expires <= self._now():
            raise AccessDenied("grant expired")
        if grant.project_id != project_id:
            raise AccessDenied("grant is for another project")
        if action not in grant.allowed_actions:
            raise AccessDenied(f"action {action!r} not granted")
        if scope is not None and not set(scope) <= set(grant.allowed_scopes):
            raise AccessDenied("requested scope exceeds grant")
        if level is not None and ContextLevel(level).rank > grant.level.rank:
            raise AccessDenied("requested context level exceeds grant")

    @staticmethod
    def _allowed(rec: dict, grant: AccessGrant, destination: bool = True) -> bool:
        return (rec["project_id"] == grant.project_id
                and rec["kind"] in grant.allowed_source_kinds
                and set(rec["scope"]) <= set(grant.allowed_scopes)
                and (not destination or grant.destination in rec["allowed_destinations"]))

    def _snapshot(self, snapshot_id: str, project_id: str) -> tuple[Snapshot, dict[str, dict]]:
        row = self._db.execute("SELECT data FROM snapshots WHERE snapshot_id=? AND project_id=?",
                               (snapshot_id, project_id)).fetchone()
        if row is None:
            raise SnapshotNotFound("snapshot not found")
        snap = Snapshot.from_dict(json.loads(row[0]))
        state = {}
        for sid, rev, commit in self._db.execute(
                "SELECT source_id, revision, commit_sha FROM snapshot_sources WHERE snapshot_id=?", (snapshot_id,)):
            meta = json.loads(self._db.execute(
                "SELECT meta FROM source_revisions WHERE project_id=? AND source_id=? AND revision=?",
                (project_id, sid, rev)).fetchone()[0])
            meta["commit"] = commit
            state[sid] = meta
        return snap, state

    # -- reads ----------------------------------------------------------------
    def get_snapshot(self, request: SnapshotRequest, grant: AccessGrant) -> Snapshot:
        self._check(grant, request.project_id, "get_snapshot")
        rev = request.approved_local_revision
        if not 0 <= rev <= self._local_revision(request.project_id):
            raise InvalidRequest("unknown approved_local_revision")
        if request.requested_index_version not in (None, self.index_version):
            raise InvalidRequest("requested_index_version not available")
        sid = "ms-" + _hash_json([request.project_id, request.base_sha, rev,
                                  self.index_version, self.provider_id])[:16]
        if request.existing_snapshot_id not in (None, sid):
            raise SnapshotNotFound("snapshot not found")
        row = self._db.execute("SELECT data FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
        if row:
            return Snapshot.from_dict(json.loads(row[0]))
        state = self._state(request.project_id, rev)
        manifest = sorted((r["source_id"], r["revision"], r["sha256"]) for r in state.values())
        snap = Snapshot(
            api_version=self.api_version, project_id=request.project_id, snapshot_id=sid,
            base_sha=request.base_sha, local_revision=rev, source_manifest_hash=_hash_json(manifest),
            index_version=self.index_version, provider_id=self.provider_id,
            provider_version=self.provider_version, created_at=self._now().isoformat(), readiness="ready")
        with self._tx():
            row = self._db.execute("SELECT data FROM snapshots WHERE snapshot_id=?", (sid,)).fetchone()
            if row:  # created concurrently by another instance
                return Snapshot.from_dict(json.loads(row[0]))
            self._db.execute("INSERT INTO snapshots VALUES (?,?,?)",
                             (sid, request.project_id, json.dumps(snap.to_dict())))
            self._db.executemany("INSERT INTO snapshot_sources VALUES (?,?,?,?,?)",
                                 [(sid, r["source_id"], r["revision"], r["sha256"], r["commit"])
                                  for r in state.values()])
        return snap

    def retrieve(self, request: RetrievalRequest, grant: AccessGrant) -> RetrievalResult:
        self._check(grant, request.project_id, "retrieve", request.scope, request.context_level)
        snap, state = self._snapshot(request.snapshot_id, request.project_id)
        # grant prefilter: required refs are looked up in ``visible`` only
        visible = {sid: r for sid, r in state.items() if self._allowed(r, grant)}
        # every request filter applies BEFORE the FTS corpus is built, so excluded sources
        # cannot influence bm25, traces or notes.
        # ponytail: superseded/inactive sources are excluded from ranking (still reachable as required refs)
        corpus = {sid: r for sid, r in visible.items()
                  if r["status"] == "active" and set(r["scope"]) & set(request.scope)}
        terms = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in request.query).split()

        def search():
            if snap.index_version != self.index_version:
                raise LookupError(f"snapshot is pinned to index_version {snap.index_version!r} but this "
                                  f"provider runs {self.index_version!r}; take a new snapshot")
            return self._rank(request, snap, corpus, terms)

        no_query = (lambda: ([], lambda rec: 0.0, [], {}))
        return self._assemble(request, grant, visible, search if terms else no_query, [])

    def get_related(self, request: RelatedRequest, grant: AccessGrant) -> RetrievalResult:
        self._check(grant, request.project_id, "get_related", request.scope, request.context_level)
        _, state = self._snapshot(request.snapshot_id, request.project_id)
        visible = {sid: r for sid, r in state.items()
                   if self._allowed(r, grant) and set(r["scope"]) & set(request.scope)}
        # only links of the source revision pinned in the snapshot
        links = {sid: [d for (d,) in self._db.execute(
            "SELECT dst FROM links WHERE project_id=? AND src=? AND src_revision=? ORDER BY rowid",
            (request.project_id, sid, rec["revision"]))] for sid, rec in visible.items()}
        missing_seeds = [s for s in request.seed_refs if s not in visible]
        seen = set(request.seed_refs)
        frontier = [s for s in request.seed_refs if s in visible]
        found = []
        # explicit links only; never traverse through a forbidden node
        for depth in range(1, max(request.max_depth, 0) + 1):
            nxt = []
            for src in frontier:
                for dst in links.get(src, []):
                    if dst in seen or dst not in visible or len(seen) >= request.budget.max_nodes:
                        continue
                    seen.add(dst)
                    nxt.append(dst)
                    found.append((dst, None, f"link depth {depth}"))
            frontier = nxt

        def related():
            return found, (lambda rec: None), [], {}

        return self._assemble(request, grant, visible, related, missing_seeds)

    def _rank(self, request, snap, corpus: dict[str, dict], terms: list[str]):
        """Ranking step of ``retrieve`` -> (ranked, score_of, notes, trace[, extra]); subclasses
        replace it. ``extra`` may carry ``metrics``, ``fallback_reason`` and ``partial``."""
        hits, notes, trace = self._search(request.project_id, corpus, terms)
        return self._order(hits, corpus), (lambda rec: hits.get(rec["source_id"], {}).get("score", 0.0)), notes, trace

    @staticmethod
    def _order(hits: dict[str, dict], corpus: dict[str, dict]) -> list[tuple[str, float, str]]:
        return sorted(((sid, h["score"], h["reason"]) for sid, h in hits.items()),
                      key=lambda x: (-x[1], TRUST_RANK[corpus[x[0]]["trust"]], x[0]))

    def _search(self, project_id: str, visible: dict[str, dict], terms: list[str]):
        """FTS5 over an in-memory table holding ONLY the permitted chunks.
        Raises sqlite3.Error / LookupError when the derived index is unusable."""
        return self._match(self._chunks(project_id, visible), terms)

    def _chunks(self, project_id: str, visible: dict[str, dict]) -> list[tuple]:
        """(source_id, anchor, title, heading, body) of every chunk of ``visible``, digest-checked."""
        idx = self._index()
        try:
            have = {(s, r): (h, d) for s, r, h, d in idx.execute(
                "SELECT source_id, revision, sha256, chunks_digest FROM indexed_sources WHERE project_id=?",
                (project_id,))}
            rows, stale = [], 0
            for sid, rec in sorted(visible.items()):
                got = idx.execute("SELECT n, anchor, title, heading, body FROM chunks WHERE "
                                  "project_id=? AND source_id=? AND revision=? ORDER BY n",
                                  (project_id, sid, rec["revision"])).fetchall()
                if have.get((sid, rec["revision"])) != (rec["sha256"], _hash_json([list(r) for r in got])):
                    stale += 1
                rows += [(sid, *r[1:]) for r in got]
            if stale:
                raise LookupError(f"index is missing or altered for {stale} permitted source revision(s); "
                                  "run rebuild()")
        finally:
            idx.close()
        return rows

    def _match(self, rows: list[tuple], terms: list[str]):
        """Term matching over ``rows`` = (key, anchor, title, heading, body): one hit per key."""
        mem = sqlite3.connect(":memory:")
        for tok in self.tokenizers:
            mem.execute(f"CREATE VIRTUAL TABLE q_{tok} USING fts5(title, heading, body, tokenize='{tok}')")
            mem.executemany(f"INSERT INTO q_{tok}(rowid, title, heading, body) VALUES (?,?,?,?)",
                            [(i, r[2], r[3], r[4]) for i, r in enumerate(rows)])
        per_source: dict[str, dict] = {}
        notes, misses = [], []
        for term in dict.fromkeys(terms):
            plans = []
            symbolic = any(not ch.isalnum() for ch in term)
            if "trigram" in self.tokenizers and len(term) >= 3:
                plans.append(("trigram", _fts_phrase(term)))
            # unicode61 splits on symbols ("∇·u" -> "u"): only use it for symbol terms if trigram can't
            if "unicode61" in self.tokenizers and not (symbolic and plans):
                plans.append(("unicode61", _fts_phrase(term)))
                if self.short_term_prefix and len(term) < 3:
                    plans.append(("unicode61-prefix", _fts_phrase(term) + " *"))
            hit_any = False
            for label, expr in plans:
                table = "q_" + label.split("-")[0]
                # terms are control-char free and phrase-quoted; any remaining error -> unavailable
                found = mem.execute(f"SELECT rowid, bm25({table}) FROM {table} WHERE {table} MATCH ?",
                                    (expr,)).fetchall()
                if symbolic and label != "trigram":  # unicode61 dropped the symbols: require the literal term
                    found = [(i, b) for i, b in found if term.lower() in "\n".join(rows[i][2:]).lower()]
                for rowid, bm25 in found:
                    hit_any = True
                    h = per_source.setdefault(rows[rowid][0], {"terms": {}, "tokenizers": set(), "anchor": {}})
                    h["tokenizers"].add(label)
                    best = h["terms"].get(term)
                    if best is None or -bm25 > best:
                        h["terms"][term] = -bm25
                        h["anchor"][term] = rows[rowid][1]
            if not hit_any:
                misses.append(term)
                if not plans:
                    notes.append(f"query term {term!r} is not searchable with tokenizers {list(self.tokenizers)}")
        mem.close()
        hits = {}
        for sid, h in per_source.items():
            rel = sum(max(v, 0.0) for v in h["terms"].values())
            anchors = sorted(set(h["anchor"].values()))
            hits[sid] = {"score": round(len(h["terms"]) + rel / (1 + rel), 6),
                         "reason": f"fts[{'+'.join(sorted(h['tokenizers']))}] {len(h['terms'])}/"
                                   f"{len(dict.fromkeys(terms))} terms; sections {anchors}"}
        trace = {"tokenizers": {sid: sorted(h["tokenizers"]) for sid, h in per_source.items()},
                 "missed_terms": misses}
        return hits, notes, trace

    @staticmethod
    def _ref(rec: dict, reason: str, score: float | None) -> Ref:
        # ponytail: ~4 chars per token; real token counting is the runtime's job
        return Ref(source_id=rec["source_id"], revision=rec["revision"], sha256=rec["sha256"],
                   locator=rec["locator"], trust=Trust(rec["trust"]), reason=reason, score=score,
                   token_estimate=max(1, rec.get("chars", 0) // 4))

    @staticmethod
    def _conflicts(visible: dict[str, dict]) -> list[str]:
        """Surface (not hide) conflicting official records; ``visible`` holds only returned sources,
        so notes never mention anything else."""
        ids = list(visible)
        notes, claims = [], {}
        for sid in ids:
            target = (visible[sid].get("supersedes") or "").partition("@")[0]
            if not target or visible[sid]["status"] != "active":
                continue
            claims.setdefault(target, []).append(sid)
            prev = visible.get(target)
            if prev is not None and prev["status"] == "active":
                notes.append(f"conflict: {sid} supersedes {target}, but {target} is still active")
        for target, by in sorted(claims.items()):
            if len(by) > 1:  # the target is named only if it is itself returned
                notes.append(f"conflict: {sorted(by)} all supersede "
                             + (target if target in visible else "the same record"))
        return notes

    def _assemble(self, request, grant, visible, search, missing) -> RetrievalResult:
        budget = request.budget
        refs: list[Ref] = []
        missing = list(missing)
        notes: list[str] = []
        tokens = 0
        ranked, score_of, trace, status, fallback, extra = [], (lambda rec: None), {}, None, None, {}
        # 1. exact lookup + budget of required refs, before and independent of the index/ranking
        required = []
        for raw in dict.fromkeys(request.required_refs):
            sid, _, rev = raw.partition("@")
            rec = visible.get(sid)
            if rec is None or (rev and rev != str(rec["revision"])):
                missing.append(raw)
                continue
            est = self._ref(rec, "required", None).token_estimate
            if len(required) >= budget.max_results or tokens + est > budget.max_tokens:
                missing.append(raw)
                notes.append(f"required ref {raw} does not fit the budget")
                continue
            required.append(rec)
            tokens += est
        if missing:
            status, tokens = RetrievalStatus.BLOCKED, 0
        else:
            try:
                ranked, score_of, extra_notes, trace, *rest = search()
                notes += extra_notes
                extra = rest[0] if rest else {}
                fallback = extra.get("fallback_reason")
            except (sqlite3.Error, LookupError) as e:
                status, tokens = RetrievalStatus.UNAVAILABLE, 0
                extra = {"metrics": getattr(e, "metrics", {})}  # work a subclass did before failing
                fallback = f"index unavailable: {e}" if isinstance(e, LookupError) else \
                    f"index unavailable: {type(e).__name__}; run rebuild()"
        if status is None:
            refs = [self._ref(rec, "required", score_of(rec)) for rec in required]
            required_ids = {rec["source_id"] for rec in required}
            dropped = 0
            for sid, score, reason in ranked:  # one ref per source: sections are deduped in _search
                if sid in required_ids:
                    continue
                ref = self._ref(visible[sid], reason, score)
                if len(refs) >= budget.max_results or tokens + ref.token_estimate > budget.max_tokens:
                    dropped += 1
                    continue
                refs.append(ref)
                tokens += ref.token_estimate
            status = RetrievalStatus.PARTIAL if dropped or extra.get("partial") else RetrievalStatus.COMPLETE
            if dropped:
                notes.append(f"{dropped} candidate(s) dropped by budget")
            notes += self._conflicts({r.source_id: visible[r.source_id] for r in refs})
        # provider-generated key: the same request_id under another grant/snapshot never collides
        grant_hash = _hash_json(grant.to_dict())
        trace_ref = "trace-" + _hash_json([request.project_id, request.snapshot_id, request.request_id,
                                           grant_hash])[:24]
        trace = {**trace, "request_id": request.request_id, "candidates": [r[0] for r in ranked],
                 "returned": [r.source_id for r in refs], "status": status.value}
        with self._tx():
            self._db.execute("INSERT OR REPLACE INTO retrieval_traces VALUES (?,?,?,?)",
                             (trace_ref, request.project_id, grant_hash, json.dumps(trace, ensure_ascii=False)))
        return RetrievalResult(
            request_id=request.request_id, snapshot_id=request.snapshot_id,
            provider_id=self.provider_id, provider_version=self.provider_version,
            refs=tuple(refs), status=status, required_missing=tuple(missing), trace_ref=trace_ref,
            metrics={"candidates": len(ranked), "returned": len(refs), "tokens": tokens, "model_calls": 0,
                     **self._metric_defaults, **extra.get("metrics", {})},
            coverage_notes=tuple(notes), fallback_reason=fallback)

    def trace(self, trace_ref: str, grant: AccessGrant) -> dict | None:
        """A trace lists what its grant could see, so only that same (still valid) grant may read
        it. Unknown and foreign traces both return None (no existence oracle)."""
        self._check(grant, grant.project_id, "retrieve")
        row = self._db.execute("SELECT data FROM retrieval_traces WHERE trace_ref=? AND project_id=? AND "
                               "grant_hash=?", (trace_ref, grant.project_id, _hash_json(grant.to_dict()))).fetchone()
        return json.loads(row[0]) if row else None

    # -- writes ---------------------------------------------------------------
    def _replay(self, kind: str, request, receipt_type) -> Any:
        row = self._db.execute("SELECT payload_hash, receipt FROM write_receipts WHERE project_id=? AND kind=? "
                               "AND key=?", (request.project_id, kind, request.idempotency_key)).fetchone()
        if row is None:
            return None
        receipt = receipt_type.from_dict(json.loads(row[1]))
        if row[0] != _hash_json(request.to_dict()):
            return replace(receipt, status=WriteStatus.CONFLICT, error_code="idempotency_key_reused")
        return replace(receipt, status=WriteStatus.ALREADY_APPLIED)

    def _save_receipt(self, kind: str, receipt) -> None:
        self._db.execute("INSERT INTO write_receipts VALUES (?,?,?,?,?)",
                         (receipt.project_id, kind, receipt.key, receipt.result_hash,
                          json.dumps(receipt.to_dict())))

    def _verify_staged(self, refs, scope, grant, approval_ref, state, source_commit):
        """Returns (error_code, [(meta, commit, text)]). Runs inside the write transaction."""
        unique: dict[str, Ref] = {}
        for ref in refs:  # identical duplicates collapse; two versions of one source are rejected
            key = (ref.source_id, ref.revision, ref.sha256, ref.locator, ref.trust)
            prior = unique.setdefault(ref.source_id, ref)
            if (prior.source_id, prior.revision, prior.sha256, prior.locator, prior.trust) != key:
                return "duplicate_source_in_request", []
        loaded = []
        for ref in unique.values():
            row = self._db.execute("SELECT meta, commit_sha FROM staged WHERE project_id=? AND source_id=? "
                                   "AND revision=?", (grant.project_id, ref.source_id, ref.revision)).fetchone()
            if row is None:
                return "source_not_found", []
            rec, staged_commit = json.loads(row[0]), row[1]
            if (ref.sha256, ref.locator, ref.trust.value) != (rec["sha256"], rec["locator"], rec["trust"]):
                return "source_mismatch", []
            if not self._allowed(rec, grant, destination=False) or not set(rec["scope"]) <= set(scope):
                return "out_of_scope", []
            prev = state.get(ref.source_id)
            # the revision being replaced must also be within the grant/scope (ADR-0003 M8)
            if prev and (not self._allowed(prev, grant, destination=False)
                         or not set(prev["scope"]) <= set(scope)):
                return "out_of_scope", []
            if rec["revision"] != (prev["revision"] + 1 if prev else 1):
                return "bad_revision", []
            if rec["trust"] == Trust.USER_DECISION.value and not approval_ref:
                return "approval_required", []
            try:  # the exact bytes must be in Git at the commit (never the working tree)
                full, text = self._read(grant.project_id, source_commit or staged_commit, rec)
            except GitSourceError:
                return "source_bytes_unverified", []
            loaded.append((rec, full, text))
        return None, loaded

    def _apply(self, kind, request, loaded) -> WriteReceipt:
        """Inside the caller's write transaction."""
        rev = self._local_revision(request.project_id) + 1
        receipt = WriteReceipt(
            project_id=request.project_id, key=request.idempotency_key, status=WriteStatus.APPLIED,
            write_id="mw-" + _hash_json([request.project_id, kind, request.idempotency_key])[:12],
            source_revision=rev, index_version=self.index_version, result_hash=_hash_json(request.to_dict()))
        self._publish(request.project_id, rev, loaded)
        if kind == "commit":
            self._db.execute("UPDATE proposals SET committed=1 WHERE project_id=? AND proposal_id=?",
                             (request.project_id, request.proposal_id))
        self._save_receipt(kind, receipt)
        return receipt

    @staticmethod
    def _write_fail(request, status, code) -> WriteReceipt:
        return WriteReceipt(project_id=request.project_id, key=request.idempotency_key,
                            status=status, error_code=code)

    def _write(self, kind, request, grant, refs, approval_ref, source_commit, precheck) -> WriteReceipt:
        """Replay, checks and publish under ONE ``BEGIN IMMEDIATE`` (Git reads included), so a
        concurrent duplicate sees the first receipt instead of racing it. Index update follows."""
        # ponytail: the write lock is held across Git reads; fine for M1's single local writer
        with self._tx():
            replay = self._replay(kind, request, WriteReceipt)
            if replay:
                return replay
            err = precheck()
            if err:
                return self._write_fail(request, *err)
            rev = self._local_revision(request.project_id)
            if request.expected_revision != rev:
                return self._write_fail(request, WriteStatus.CONFLICT, "expected_revision_mismatch")
            code, loaded = self._verify_staged(refs, request.scope, grant, approval_ref,
                                               self._state(request.project_id, rev), source_commit)
            if code:
                return self._write_fail(request, WriteStatus.REJECTED, code)
            receipt = self._apply(kind, request, loaded)
        self._index_sources([(request.project_id, m, t) for m, _, t in loaded])
        return receipt

    def ingest(self, request: IngestRequest, grant: AccessGrant) -> WriteReceipt:
        self._check(grant, request.project_id, "ingest", request.scope)

        def precheck():
            # ADR-0004 F6 (contract rule): bytes must come from a Git commit,
            # so approved_local_revision alone is not enough
            if request.source_commit is None:
                return WriteStatus.REJECTED, "source_commit_required"
            return None

        return self._write("ingest", request, grant, request.source_refs, request.approval_ref,
                           request.source_commit, precheck)

    def propose_update(self, request: ProposalRequest, grant: AccessGrant) -> ProposalReceipt:
        self._check(grant, request.project_id, "propose_update", request.scope)

        def fail(status, code):
            return ProposalReceipt(project_id=request.project_id, key=request.idempotency_key,
                                   status=status, error_code=code)

        with self._tx():
            replay = self._replay("propose", request, ProposalReceipt)
            if replay:
                return replay
            rev = self._local_revision(request.project_id)
            if request.expected_revision != rev:
                return fail(WriteStatus.CONFLICT, "expected_revision_mismatch")
            state = self._state(request.project_id, rev)
            for ref in request.source_refs:
                rec = state.get(ref.source_id)
                if (rec is None or not self._allowed(rec, grant, destination=False)
                        or not set(rec["scope"]) <= set(request.scope)
                        or (ref.revision, ref.sha256, ref.locator, ref.trust.value)
                        != (rec["revision"], rec["sha256"], rec["locator"], rec["trust"])):
                    return fail(WriteStatus.REJECTED, "source_mismatch")
            pid = "mp-" + _hash_json([request.project_id, request.idempotency_key])[:12]
            receipt = ProposalReceipt(
                project_id=request.project_id, key=request.idempotency_key, status=WriteStatus.PENDING,
                proposal_id=pid, source_revision=rev, index_version=self.index_version,
                result_hash=_hash_json(request.to_dict()))
            # pending only; sources untouched
            self._db.execute("INSERT OR REPLACE INTO proposals(project_id, proposal_id, request) VALUES (?,?,?)",
                             (request.project_id, pid, json.dumps(request.to_dict(), ensure_ascii=False)))
            self._save_receipt("propose", receipt)
        return receipt

    def commit_update(self, request: CommitRequest, grant: AccessGrant) -> WriteReceipt:
        self._check(grant, request.project_id, "commit_update", request.scope)

        def precheck():
            if not request.approval_ref:
                return WriteStatus.REJECTED, "approval_required"
            row = self._db.execute("SELECT committed FROM proposals WHERE project_id=? AND proposal_id=?",
                                   (request.project_id, request.proposal_id)).fetchone()
            if row is None:
                return WriteStatus.REJECTED, "proposal_not_found"
            if row[0]:
                return WriteStatus.REJECTED, "proposal_already_committed"
            return None

        # ponytail: committed refs are not cross-checked against the proposal payload
        return self._write("commit", request, grant, request.committed_source_refs, request.approval_ref,
                           None, precheck)

_MD_LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>#]+)")


def _derive_links(meta: dict, text: str, state: dict[str, dict]) -> list[str]:
    """Explicit references in a Markdown source: relative links to catalogued locators and
    whole-word mentions of decision source_ids."""
    by_locator = {r["locator"]: sid for sid, r in state.items()}
    out = []
    for target in _MD_LINK.findall(text):
        if "://" in target or target.startswith("mailto:"):
            continue
        path = target[1:] if target.startswith("/") else posixpath.join(posixpath.dirname(meta["locator"]), target)
        sid = by_locator.get(posixpath.normpath(path))
        if sid:
            out.append(sid)
    for sid, rec in sorted(state.items()):
        if rec["kind"] == "decision" and re.search(r"(?<![\w-])" + re.escape(sid) + r"(?![\w-])", text):
            out.append(sid)
    return [s for s in dict.fromkeys(out) if s != meta["source_id"]]
