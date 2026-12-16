# ADR-0003 — P2 provisional interpretations of unclear spec points

- Date: 2026-12-16 · Status: **provisional**. Each item is the conservative default chosen in P2. The human may override any of them, and each becomes final when P4 uses it.

## Runtime (`src/maestro`)
| # | Spec gap | Chosen default |
|---|---|---|
| R1 | Format of the verification-check registry | Keys of a `[checks]` table in `orchestration/config.toml`. No config means no registered checks, so a plan with integration checks is rejected |
| R2 | Where `models.yaml` is read | The working tree at snapshot time (not base_sha). The frozen `routing-vN.json` is authoritative afterwards |
| R3 | Name of the draft-time policy snapshot | `routing-draft.json` (the spec gives no name) |
| R4 | `flow new` base ref | Always HEAD. §6 defines no flag, so none was invented |
| R5 | States that allow a new spec/plan | specified, implementing, validating, reviewing, responding. `needs_decision` and `interrupted` leave only through their own rows |
| R6 | Decision ID inside a context bundle | The filename stem of `docs/decisions/*.md`. Every file is included (no topic filtering yet) |
| R7 | `basis` targets | Only `clarifications` IDs, not `open_questions` |
| R8 | Review budget check | `max_review_calls ≥ rounds × (2 if parallel else 1)`. Extra rounds are not rejected (they need HITL approval later) |
| R9 | Version numbering | routing-vN uses N = plan_version. brief_version is the current or next one. plan_version is exactly current + 1 |
| R10 | Numbers in brief/plan | Integers only. Any JSON float is rejected, because JSON Schema `integer` accepts `1.0` |
| R11 | Artifact authority | The SQLite artifact record is authoritative. An unrecorded file in a run dir (debris from a failed attempt) may be replaced; a recorded one never is |

## Memory interface (`packages/memory-interface`)
| # | Spec gap | Chosen default |
|---|---|---|
| M1 | Grant fields "principal/job_id", "destination/provider" | Separate `principal` and `job_id`; a single `destination` matched against a source's `allowed_destinations` |
| M2 | Scope on writes (the type table omits it) | Required `scope` field on Ingest/Proposal/Commit requests |
| M3 | Meaning of `expected_revision` | The project's local revision counter (the same number as `Snapshot.local_revision`) |
| M4 | `required_refs` format | `"ID"` or `"ID@REV"` |
| M5 | Required refs vs request scope | Filtered by the **grant** (the security boundary), not by the request's topical scope |
| M6 | Blocked result | Returns no refs at all; failures are listed in `required_missing` |
| M7 | Raise vs status | Unauthorized or malformed calls raise (`InvalidRequest`, `AccessDenied`, `SnapshotNotFound`). Outcomes of authorized calls are statuses |
| M8 | Writes over sources the grant can't read | Rejected: both the new revision and the revision it replaces must be within the grant and scope |
| M9 | Unknown fields in `from_dict` | Rejected (strict). Revisit if v1.x peers need forward compatibility |
| M10 | Not yet modelled | `stale`/`unsupported` statuses, conflict surfacing between official records, index-only commits |
