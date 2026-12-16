"""The MemoryProvider protocol (API v1).

Only the trusted runtime calls a provider; the grant is issued by the runtime
and is never taken from model input. Error-vs-status rules: see ``errors``.
Grant ``allowed_actions`` uses the method names below.
"""

from typing import Protocol

from .types import (
    AccessGrant,
    CommitRequest,
    IngestRequest,
    ProposalReceipt,
    ProposalRequest,
    RelatedRequest,
    RetrievalRequest,
    RetrievalResult,
    Snapshot,
    SnapshotRequest,
    WriteReceipt,
)

ACTIONS = ("get_snapshot", "retrieve", "get_related", "ingest", "propose_update", "commit_update")


class MemoryProvider(Protocol):
    api_version: str
    provider_id: str

    def get_snapshot(self, request: SnapshotRequest, grant: AccessGrant) -> Snapshot: ...
    def retrieve(self, request: RetrievalRequest, grant: AccessGrant) -> RetrievalResult: ...
    def get_related(self, request: RelatedRequest, grant: AccessGrant) -> RetrievalResult: ...
    def ingest(self, request: IngestRequest, grant: AccessGrant) -> WriteReceipt: ...
    def propose_update(self, request: ProposalRequest, grant: AccessGrant) -> ProposalReceipt: ...
    def commit_update(self, request: CommitRequest, grant: AccessGrant) -> WriteReceipt: ...
