"""Memory Provider API v1 types.

Every type is a frozen dataclass with ``to_dict()`` (JSON-ready) and
``from_dict()`` (validates required fields, types and enum values, rejects
unknown fields, raises ``InvalidRequest``). Lists are stored as tuples.
"""

from __future__ import annotations

import dataclasses
import types as _types
from enum import Enum
from typing import Any, Union, get_args, get_origin, get_type_hints

from .errors import InvalidRequest

API_VERSION = "1.0"


class ContextLevel(str, Enum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"

    @property
    def rank(self) -> int:
        return int(self.value[1])


class RetrievalStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    UNSUPPORTED = "unsupported"


class WriteStatus(str, Enum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    PENDING = "pending"
    CONFLICT = "conflict"
    REJECTED = "rejected"


class Trust(str, Enum):
    VERIFIED = "verified"
    USER_DECISION = "user_decision"
    OBSERVED = "observed"
    HYPOTHESIS = "hypothesis"
    UNTRUSTED_SUMMARY = "untrusted_summary"


def _encode(v: Any) -> Any:
    if isinstance(v, Enum):
        return v.value
    if isinstance(v, _Record):
        return v.to_dict()
    if isinstance(v, (list, tuple)):
        return [_encode(x) for x in v]
    if isinstance(v, dict):
        return {k: _encode(x) for k, x in v.items()}
    return v


def _decode(tp: Any, v: Any, where: str) -> Any:
    if get_origin(tp) in (Union, _types.UnionType):  # only X | None is used
        if v is None:
            return None
        tp = next(a for a in get_args(tp) if a is not type(None))
    if v is None:
        raise InvalidRequest(f"{where}: must not be null")
    origin = get_origin(tp)
    if origin is tuple:
        if not isinstance(v, (list, tuple)):
            raise InvalidRequest(f"{where}: expected a list")
        item = get_args(tp)[0]
        return tuple(_decode(item, x, f"{where}[{i}]") for i, x in enumerate(v))
    if tp is dict or origin is dict:
        if not isinstance(v, dict):
            raise InvalidRequest(f"{where}: expected an object")
        return dict(v)  # ponytail: free-form dict values are not type-checked
    if isinstance(tp, type) and issubclass(tp, Enum):
        try:
            return tp(v)
        except ValueError:
            raise InvalidRequest(f"{where}: invalid value {v!r}") from None
    if isinstance(tp, type) and issubclass(tp, _Record):
        return tp.from_dict(v)
    if tp is float and isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if tp in (str, int, bool) and isinstance(v, tp) and (tp is bool or not isinstance(v, bool)):
        return v
    if tp is Any:
        return v
    raise InvalidRequest(f"{where}: expected {getattr(tp, '__name__', tp)}, got {type(v).__name__}")


class _Record:
    def to_dict(self) -> dict[str, Any]:
        return {f.name: _encode(getattr(self, f.name)) for f in dataclasses.fields(self)}

    @classmethod
    def from_dict(cls, data: Any):
        name = cls.__name__
        if not isinstance(data, dict):
            raise InvalidRequest(f"{name}: expected an object")
        fields = {f.name: f for f in dataclasses.fields(cls)}
        unknown = sorted(set(data) - set(fields))
        if unknown:
            raise InvalidRequest(f"{name}: unknown fields {unknown}")
        hints = get_type_hints(cls)
        kwargs = {}
        for fname, f in fields.items():
            if fname in data:
                kwargs[fname] = _decode(hints[fname], data[fname], f"{name}.{fname}")
            elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise InvalidRequest(f"{name}.{fname}: required field missing")
        return cls(**kwargs)


_frozen = dataclasses.dataclass(frozen=True)
_StrList = tuple[str, ...]


@_frozen
class AccessGrant(_Record):
    project_id: str
    principal: str
    job_id: str
    role: str
    level: ContextLevel
    allowed_scopes: _StrList
    allowed_source_kinds: _StrList
    destination: str
    allowed_actions: _StrList
    policy_hash: str
    expires_at: str  # ISO 8601 with timezone


@_frozen
class SnapshotRequest(_Record):
    project_id: str
    base_sha: str
    approved_local_revision: int
    existing_snapshot_id: str | None = None
    requested_index_version: str | None = None


@_frozen
class Snapshot(_Record):
    api_version: str
    project_id: str
    snapshot_id: str
    base_sha: str
    local_revision: int
    source_manifest_hash: str
    index_version: str
    provider_id: str
    provider_version: str
    created_at: str
    readiness: str


@_frozen
class Budget(_Record):
    max_nodes: int
    max_results: int
    max_tokens: int
    max_model_calls: int
    max_elapsed_ms: int
    max_cost: float | None = None


@_frozen
class RetrievalRequest(_Record):
    project_id: str
    run_id: str
    task_id: str
    snapshot_id: str
    purpose: str
    query: str
    required_refs: _StrList  # "SOURCE_ID" or "SOURCE_ID@REVISION"
    scope: _StrList
    context_level: ContextLevel
    budget: Budget
    request_id: str


@_frozen
class RelatedRequest(_Record):
    project_id: str
    run_id: str
    task_id: str
    snapshot_id: str
    purpose: str
    seed_refs: _StrList
    max_depth: int
    required_refs: _StrList
    scope: _StrList
    context_level: ContextLevel
    budget: Budget
    request_id: str


@_frozen
class Ref(_Record):
    source_id: str
    revision: int
    sha256: str
    locator: str
    trust: Trust
    reason: str = ""
    score: float | None = None
    token_estimate: int = 0


@_frozen
class RetrievalResult(_Record):
    request_id: str
    snapshot_id: str
    provider_id: str
    provider_version: str
    refs: tuple[Ref, ...]
    status: RetrievalStatus
    required_missing: _StrList = ()
    trace_ref: str | None = None
    metrics: dict[str, Any] = dataclasses.field(default_factory=dict)
    coverage_notes: _StrList = ()
    fallback_reason: str | None = None


@_frozen
class IngestRequest(_Record):
    project_id: str
    source_refs: tuple[Ref, ...]
    scope: _StrList
    expected_revision: int
    idempotency_key: str
    source_commit: str | None = None
    approved_local_revision: int | None = None
    approval_ref: str | None = None


@_frozen
class ProposalRequest(_Record):
    project_id: str
    source_refs: tuple[Ref, ...]
    proposal_kind: str
    payload: dict[str, Any]
    scope: _StrList
    expected_revision: int
    idempotency_key: str


@_frozen
class CommitRequest(_Record):
    project_id: str
    proposal_id: str
    committed_source_refs: tuple[Ref, ...]
    scope: _StrList
    expected_revision: int
    idempotency_key: str
    approval_ref: str | None = None


@_frozen
class WriteReceipt(_Record):
    project_id: str
    key: str
    status: WriteStatus
    write_id: str | None = None
    source_revision: int | None = None
    index_version: str | None = None
    error_code: str | None = None
    result_hash: str | None = None


@_frozen
class ProposalReceipt(_Record):
    project_id: str
    key: str
    status: WriteStatus
    proposal_id: str | None = None
    source_revision: int | None = None
    index_version: str | None = None
    error_code: str | None = None
    result_hash: str | None = None
