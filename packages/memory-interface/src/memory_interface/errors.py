"""Errors raised by memory providers.

Rule: exception vs. status value
--------------------------------
Raise (nothing is read, written or returned) when the *call itself* cannot be
authorized or understood. All of these fail closed:

- ``InvalidRequest``: malformed request (missing field, bad enum value, wrong
  type, unknown local revision).
- ``AccessDenied``: the grant does not cover the call: expired or unparseable
  ``expires_at``, grant/request ``project_id`` mismatch, action not in
  ``allowed_actions``, request ``scope`` outside ``allowed_scopes``, request
  ``context_level`` above the grant ``level``.
- ``SnapshotNotFound``: unknown snapshot, or a snapshot of another project.
  Both look the same so the error is not an existence oracle.

Return a status value for outcomes of an authorized, well-formed call:

- retrieval ``blocked``: a required ref (or a related seed) is missing,
  forbidden by the current grant, has a forged revision, or does not fit the
  budget. Required refs are never silently dropped.
- retrieval ``partial`` / ``unsupported`` / ``unavailable`` / ``stale``.
- write ``conflict`` (idempotency key reused with a different payload, wrong
  ``expected_revision``) and ``rejected`` (forged or foreign source refs,
  missing approval, trust not backed by the source record).

Conflicts and unsupported features are statuses, so there are no ``Conflict``
or ``Unsupported`` exceptions.
"""


class MemoryProviderError(Exception):
    """Base class. (Not named ``MemoryError``: that would shadow the builtin.)"""


class InvalidRequest(MemoryProviderError):
    pass


class AccessDenied(MemoryProviderError):
    pass


class SnapshotNotFound(MemoryProviderError):
    pass
