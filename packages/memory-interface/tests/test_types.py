import json

import pytest

from memory_interface import (
    AccessGrant, Budget, CommitRequest, ContextLevel, IngestRequest, InvalidRequest, ProposalReceipt,
    ProposalRequest, Ref, RelatedRequest, RetrievalRequest, RetrievalResult, RetrievalStatus, Snapshot,
    SnapshotRequest, Trust, WriteReceipt, WriteStatus,
)

BUDGET = Budget(max_nodes=64, max_results=12, max_tokens=6000, max_model_calls=2, max_elapsed_ms=15000)
REF = Ref(source_id="M-0028", revision=3, sha256="a" * 64, locator="docs/memory/knowledge/poisson.md",
          trust=Trust.VERIFIED, reason="required", score=0.5, token_estimate=40)

SAMPLES = [
    AccessGrant(project_id="p-demo", principal="codex", job_id="J-1", role="lead", level=ContextLevel.L2,
                allowed_scopes=("research",), allowed_source_kinds=("knowledge",), destination="local",
                allowed_actions=("retrieve",), policy_hash="h", expires_at="2999-01-01T00:00:00+00:00"),
    SnapshotRequest(project_id="p-demo", base_sha="abc", approved_local_revision=1),
    Snapshot(api_version="1.0", project_id="p-demo", snapshot_id="ms-001", base_sha="abc", local_revision=1,
             source_manifest_hash="m", index_version="i", provider_id="fake", provider_version="0.1.0",
             created_at="2026-01-01T00:00:00+00:00", readiness="ready"),
    BUDGET,
    RetrievalRequest(project_id="p-demo", run_id="r-demo", task_id="T-1", snapshot_id="ms-001",
                     purpose="Implement sparse Poisson solver", query="경계조건 boundary conditions",
                     required_refs=("D-012", "AC-1"), scope=("research", "solver"),
                     context_level=ContextLevel.L2, budget=BUDGET, request_id="C-001"),
    RelatedRequest(project_id="p-demo", run_id="r", task_id="T", snapshot_id="ms-001", purpose="p",
                   seed_refs=("D-012",), max_depth=2, required_refs=(), scope=("solver",),
                   context_level=ContextLevel.L1, budget=BUDGET, request_id="C-2"),
    REF,
    RetrievalResult(request_id="C-001", snapshot_id="ms-001", provider_id="fake", provider_version="0.1.0",
                    refs=(REF,), status=RetrievalStatus.PARTIAL, required_missing=("AC-1",),
                    trace_ref="t", metrics={"returned": 1}, coverage_notes=("n",)),
    IngestRequest(project_id="p-demo", source_refs=(REF,), scope=("research",), expected_revision=1,
                  idempotency_key="k", source_commit="abc", approval_ref="MP-004"),
    ProposalRequest(project_id="p-demo", source_refs=(REF,), proposal_kind="update",
                    payload={"op": "replace", "text": "한국어"}, scope=("research",), expected_revision=1,
                    idempotency_key="k"),
    CommitRequest(project_id="p-demo", proposal_id="mp-1", committed_source_refs=(REF,), scope=("research",),
                  expected_revision=1, idempotency_key="k", approval_ref="MP-004"),
    WriteReceipt(project_id="p-demo", key="k", status=WriteStatus.APPLIED, write_id="w", source_revision=2,
                 index_version="i", result_hash="h"),
    ProposalReceipt(project_id="p-demo", key="k", status=WriteStatus.PENDING, proposal_id="mp-1"),
]


@pytest.mark.parametrize("obj", SAMPLES, ids=lambda o: type(o).__name__)
def test_json_round_trip(obj):
    data = json.loads(json.dumps(obj.to_dict(), ensure_ascii=False))
    assert type(obj).from_dict(data) == obj


def test_spec_example_request_parses():
    data = SAMPLES[4].to_dict()
    data["budget"]["max_cost"] = None
    req = RetrievalRequest.from_dict(data)
    assert req.context_level is ContextLevel.L2 and req.budget.max_cost is None


def _bad(data, **change):
    return {**data, **change}


@pytest.mark.parametrize("cls,data", [
    (RetrievalRequest, {k: v for k, v in SAMPLES[4].to_dict().items() if k != "snapshot_id"}),
    (RetrievalRequest, _bad(SAMPLES[4].to_dict(), context_level="L9")),
    (RetrievalRequest, _bad(SAMPLES[4].to_dict(), required_refs="D-012")),
    (RetrievalRequest, _bad(SAMPLES[4].to_dict(), extra_field=1)),
    (Budget, _bad(BUDGET.to_dict(), max_results="12")),
    (Budget, _bad(BUDGET.to_dict(), max_results=True)),
    (Ref, _bad(REF.to_dict(), trust="trusted_because_model_said_so")),
    (Ref, _bad(REF.to_dict(), revision=None)),
    (RetrievalResult, _bad(SAMPLES[7].to_dict(), status="ok")),
    (WriteReceipt, _bad(SAMPLES[11].to_dict(), status="done")),
    (AccessGrant, "not an object"),
])
def test_validation_errors(cls, data):
    with pytest.raises(InvalidRequest):
        cls.from_dict(data)
