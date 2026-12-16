"""In-memory, deterministic FakeMemoryProvider. No model calls, no I/O.

Source records are plain dicts in the contract fixture format (see
``contract``). Each project keeps a history of immutable states; state ``n``
is ``local_revision`` n (0 = empty, 1 = the loaded fixture). A snapshot pins a
project and a local revision, so later writes never change old snapshots.
Permission is checked on every call against the *current* grant, so the
effective view is the intersection of the current grant and the snapshot.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import AccessDenied, InvalidRequest, SnapshotNotFound
from .types import (
    API_VERSION,
    AccessGrant,
    CommitRequest,
    ContextLevel,
    IngestRequest,
    ProposalReceipt,
    ProposalRequest,
    Ref,
    RelatedRequest,
    RetrievalRequest,
    RetrievalResult,
    RetrievalStatus,
    Snapshot,
    SnapshotRequest,
    Trust,
    WriteReceipt,
    WriteStatus,
)

RECORD_KEYS = ("source_id", "project_id", "revision", "kind", "title", "locator", "sha256",
               "trust", "scope", "allowed_destinations", "status", "content")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_json(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, ensure_ascii=False))


def _check_record(rec: dict) -> dict:
    missing = [k for k in RECORD_KEYS if k not in rec]
    if missing:
        raise InvalidRequest(f"source record {rec.get('source_id')!r}: missing {missing}")
    if rec["sha256"] != sha256_text(rec["content"]):
        raise InvalidRequest(f"source record {rec['source_id']!r}: sha256 does not match content")
    Trust(rec["trust"])
    return json.loads(json.dumps(rec))  # private deep copy


class FakeMemoryProvider:
    api_version = API_VERSION
    provider_id = "fake"
    provider_version = "0.1.0"
    index_version = "fake-1"

    def __init__(self, fixture: dict | None = None, now: Callable[[], datetime] | None = None):
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._history: dict[str, list[dict[str, dict]]] = {}
        self._links: dict[str, dict[str, list[str]]] = {}
        self._staged: dict[tuple[str, str, int], dict] = {}
        self._snapshots: dict[str, Snapshot] = {}
        self._receipts: dict[tuple[str, str, str], tuple[str, Any]] = {}
        self._proposals: dict[tuple[str, str], ProposalRequest] = {}
        self._committed: set[tuple[str, str]] = set()
        self.traces: dict[str, dict] = {}
        fixture = fixture or {"sources": [], "links": []}
        loaded: dict[str, dict[str, dict]] = {}
        for raw in fixture["sources"]:
            rec = _check_record(raw)
            loaded.setdefault(rec["project_id"], {})[rec["source_id"]] = rec
        for project_id, state in loaded.items():
            self._history[project_id] = [{}, state]
        # ponytail: links are static fixture data, not versioned per snapshot; version them when links become writable
        for link in fixture.get("links", []):
            self._links.setdefault(link["project_id"], {}).setdefault(link["from"], []).append(link["to"])

    # -- not part of the protocol: puts committed source bytes where ingest/commit can read them
    def stage(self, record: dict) -> None:
        rec = _check_record(record)
        self._staged[(rec["project_id"], rec["source_id"], rec["revision"])] = rec

    # -- grant / visibility -------------------------------------------------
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

    def _current(self, project_id: str) -> tuple[int, dict]:
        hist = self._history.setdefault(project_id, [{}])
        return len(hist) - 1, hist[-1]

    def _snapshot_state(self, snapshot_id: str, project_id: str) -> dict:
        snap = self._snapshots.get(snapshot_id)
        if snap is None or snap.project_id != project_id:
            raise SnapshotNotFound("snapshot not found")
        return self._history[project_id][snap.local_revision]

    # -- reads --------------------------------------------------------------
    def get_snapshot(self, request: SnapshotRequest, grant: AccessGrant) -> Snapshot:
        self._check(grant, request.project_id, "get_snapshot")
        hist = self._history.setdefault(request.project_id, [{}])
        rev = request.approved_local_revision
        if not 0 <= rev < len(hist):
            raise InvalidRequest("unknown approved_local_revision")
        if request.requested_index_version not in (None, self.index_version):
            raise InvalidRequest("requested_index_version not available")
        sid = "ms-" + _hash_json([request.project_id, request.base_sha, rev,
                                  self.index_version, self.provider_id])[:16]
        if request.existing_snapshot_id not in (None, sid):
            raise SnapshotNotFound("snapshot not found")
        if sid not in self._snapshots:
            manifest = sorted((r["source_id"], r["revision"], r["sha256"]) for r in hist[rev].values())
            self._snapshots[sid] = Snapshot(
                api_version=self.api_version, project_id=request.project_id, snapshot_id=sid,
                base_sha=request.base_sha, local_revision=rev, source_manifest_hash=_hash_json(manifest),
                index_version=self.index_version, provider_id=self.provider_id,
                provider_version=self.provider_version, created_at=self._now().isoformat(),
                readiness="ready")
        return self._snapshots[sid]

    def retrieve(self, request: RetrievalRequest, grant: AccessGrant) -> RetrievalResult:
        self._check(grant, request.project_id, "retrieve", request.scope, request.context_level)
        state = self._snapshot_state(request.snapshot_id, request.project_id)
        # scope/permission prefilter happens BEFORE ranking
        visible = {sid: r for sid, r in state.items() if self._allowed(r, grant)}
        terms = [t.lower() for t in request.query.split()]
        ranked = []
        for sid, rec in visible.items():
            # ponytail: superseded/inactive sources are excluded from ranking (still reachable as required refs)
            if rec["status"] != "active" or not set(rec["scope"]) & set(request.scope):
                continue
            score = self._score(rec, terms)
            if score > 0:
                ranked.append((sid, score, "query match"))
        ranked.sort(key=lambda x: (-x[1], x[0]))
        return self._assemble(request, visible, ranked, lambda rec: self._score(rec, terms), [])

    def get_related(self, request: RelatedRequest, grant: AccessGrant) -> RetrievalResult:
        self._check(grant, request.project_id, "get_related", request.scope, request.context_level)
        state = self._snapshot_state(request.snapshot_id, request.project_id)
        visible = {sid: r for sid, r in state.items()
                   if self._allowed(r, grant) and set(r["scope"]) & set(request.scope)}
        links = self._links.get(request.project_id, {})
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
        return self._assemble(request, visible, found, lambda rec: None, missing_seeds)

    @staticmethod
    def _score(rec: dict, terms: list[str]) -> float:
        # ponytail: naive substring count; real providers use FTS/tokenizers (MEM-12)
        text = (rec["title"] + "\n" + rec["content"]).lower()
        return float(sum(1 for t in terms if t in text))

    @staticmethod
    def _ref(rec: dict, reason: str, score: float | None) -> Ref:
        # ponytail: ~4 chars per token; real token counting is the runtime's job
        return Ref(source_id=rec["source_id"], revision=rec["revision"], sha256=rec["sha256"],
                   locator=rec["locator"], trust=Trust(rec["trust"]), reason=reason, score=score,
                   token_estimate=max(1, len(rec["content"]) // 4))

    def _assemble(self, request, visible, ranked, score_of, missing) -> RetrievalResult:
        budget = request.budget
        refs: list[Ref] = []
        missing = list(missing)
        notes: list[str] = []
        tokens = 0
        required_ids = set()
        for raw in dict.fromkeys(request.required_refs):
            sid, _, rev = raw.partition("@")
            rec = visible.get(sid)
            if rec is None or (rev and rev != str(rec["revision"])):
                missing.append(raw)
                continue
            ref = self._ref(rec, "required", score_of(rec))
            if len(refs) >= budget.max_results or tokens + ref.token_estimate > budget.max_tokens:
                missing.append(raw)
                notes.append(f"required ref {raw} does not fit the budget")
                continue
            required_ids.add(sid)
            refs.append(ref)
            tokens += ref.token_estimate
        dropped = 0
        if missing:
            status, refs = RetrievalStatus.BLOCKED, []
        else:
            for sid, score, reason in ranked:
                if sid in required_ids:
                    continue
                ref = self._ref(visible[sid], reason, score)
                if len(refs) >= budget.max_results or tokens + ref.token_estimate > budget.max_tokens:
                    dropped += 1
                    continue
                refs.append(ref)
                tokens += ref.token_estimate
            status = RetrievalStatus.PARTIAL if dropped else RetrievalStatus.COMPLETE
            if dropped:
                notes.append(f"{dropped} candidate(s) dropped by budget")
        trace_ref = f"trace-{request.request_id}"
        # ponytail: one trace per request_id, overwritten on repeat
        self.traces[trace_ref] = {"candidates": [r[0] for r in ranked], "returned": [r.source_id for r in refs]}
        return RetrievalResult(
            request_id=request.request_id, snapshot_id=request.snapshot_id,
            provider_id=self.provider_id, provider_version=self.provider_version,
            refs=tuple(refs), status=status, required_missing=tuple(missing), trace_ref=trace_ref,
            metrics={"candidates": len(ranked), "returned": len(refs), "tokens": tokens, "model_calls": 0},
            coverage_notes=tuple(notes))

    # -- writes -------------------------------------------------------------
    def _replay(self, kind: str, request) -> Any:
        prior = self._receipts.get((request.project_id, kind, request.idempotency_key))
        if prior is None:
            return None
        payload_hash, receipt = prior
        if payload_hash != _hash_json(request.to_dict()):
            return replace(receipt, status=WriteStatus.CONFLICT, error_code="idempotency_key_reused")
        return replace(receipt, status=WriteStatus.ALREADY_APPLIED)

    def _verify_staged(self, refs, scope, grant, approval_ref, state) -> str | None:
        for ref in refs:
            rec = self._staged.get((grant.project_id, ref.source_id, ref.revision))
            if rec is None:
                return "source_not_found"
            if (ref.sha256, ref.locator, ref.trust.value) != (rec["sha256"], rec["locator"], rec["trust"]):
                return "source_mismatch"
            if not self._allowed(rec, grant, destination=False) or not set(rec["scope"]) <= set(scope):
                return "out_of_scope"
            prev = state.get(ref.source_id)
            # the revision being replaced must also be within the grant/scope, otherwise a narrower
            # grant could overwrite (and declassify) a source it may not even read
            if prev and (not self._allowed(prev, grant, destination=False)
                         or not set(prev["scope"]) <= set(scope)):
                return "out_of_scope"
            if rec["revision"] != (prev["revision"] + 1 if prev else 1):
                return "bad_revision"
            if rec["trust"] == Trust.USER_DECISION.value and not approval_ref:
                return "approval_required"
        return None

    def _apply(self, kind, request, refs) -> WriteReceipt:
        hist = self._history.setdefault(request.project_id, [{}])
        new_state = dict(hist[-1])
        for ref in refs:
            new_state[ref.source_id] = self._staged[(request.project_id, ref.source_id, ref.revision)]
        hist.append(new_state)
        receipt = WriteReceipt(
            project_id=request.project_id, key=request.idempotency_key, status=WriteStatus.APPLIED,
            write_id="mw-" + _hash_json([request.project_id, kind, request.idempotency_key])[:12],
            source_revision=len(hist) - 1, index_version=self.index_version,
            result_hash=_hash_json(request.to_dict()))
        self._receipts[(request.project_id, kind, request.idempotency_key)] = (receipt.result_hash, receipt)
        return receipt

    def _write_fail(self, request, status, code) -> WriteReceipt:
        return WriteReceipt(project_id=request.project_id, key=request.idempotency_key,
                            status=status, error_code=code)

    def ingest(self, request: IngestRequest, grant: AccessGrant) -> WriteReceipt:
        self._check(grant, request.project_id, "ingest", request.scope)
        replay = self._replay("ingest", request)
        if replay:
            return replay
        if not request.source_commit:  # ADR-0004 F6: the source's commit is always required
            return self._write_fail(request, WriteStatus.REJECTED, "source_commit_required")
        rev, state = self._current(request.project_id)
        if request.expected_revision != rev:
            return self._write_fail(request, WriteStatus.CONFLICT, "expected_revision_mismatch")
        err = self._verify_staged(request.source_refs, request.scope, grant, request.approval_ref, state)
        if err:
            return self._write_fail(request, WriteStatus.REJECTED, err)
        return self._apply("ingest", request, request.source_refs)

    def propose_update(self, request: ProposalRequest, grant: AccessGrant) -> ProposalReceipt:
        self._check(grant, request.project_id, "propose_update", request.scope)
        replay = self._replay("propose", request)
        if replay:
            return replay

        def fail(status, code):
            return ProposalReceipt(project_id=request.project_id, key=request.idempotency_key,
                                   status=status, error_code=code)

        rev, state = self._current(request.project_id)
        if request.expected_revision != rev:
            return fail(WriteStatus.CONFLICT, "expected_revision_mismatch")
        for ref in request.source_refs:
            rec = state.get(ref.source_id)
            if (rec is None or not self._allowed(rec, grant, destination=False)
                    or not set(rec["scope"]) <= set(request.scope)
                    or (ref.revision, ref.sha256, ref.locator, ref.trust.value)
                    != (rec["revision"], rec["sha256"], rec["locator"], rec["trust"])):
                return fail(WriteStatus.REJECTED, "source_mismatch")
        pid = "mp-" + _hash_json([request.project_id, request.idempotency_key])[:12]
        self._proposals[(request.project_id, pid)] = request  # pending only; sources untouched
        receipt = ProposalReceipt(
            project_id=request.project_id, key=request.idempotency_key, status=WriteStatus.PENDING,
            proposal_id=pid, source_revision=rev, index_version=self.index_version,
            result_hash=_hash_json(request.to_dict()))
        self._receipts[(request.project_id, "propose", request.idempotency_key)] = (receipt.result_hash, receipt)
        return receipt

    def commit_update(self, request: CommitRequest, grant: AccessGrant) -> WriteReceipt:
        self._check(grant, request.project_id, "commit_update", request.scope)
        replay = self._replay("commit", request)
        if replay:
            return replay
        if not request.approval_ref:
            return self._write_fail(request, WriteStatus.REJECTED, "approval_required")
        key = (request.project_id, request.proposal_id)
        if key not in self._proposals:
            return self._write_fail(request, WriteStatus.REJECTED, "proposal_not_found")
        if key in self._committed:
            return self._write_fail(request, WriteStatus.REJECTED, "proposal_already_committed")
        rev, state = self._current(request.project_id)
        if request.expected_revision != rev:
            return self._write_fail(request, WriteStatus.CONFLICT, "expected_revision_mismatch")
        # ponytail: committed refs are not cross-checked against the proposal payload
        err = self._verify_staged(request.committed_source_refs, request.scope, grant,
                                  request.approval_ref, state)
        if err:
            return self._write_fail(request, WriteStatus.REJECTED, err)
        self._committed.add(key)
        return self._apply("commit", request, request.committed_source_refs)
