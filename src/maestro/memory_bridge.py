"""Runtime side of the Memory Provider API v1 (ADR-0001 C10): provider loading by config name,
grant issuing, the draft-time snapshot, packet retrieval and the proposal outbox.

The runtime is the only grant issuer; grants are short-lived and derived from role + level.

`orchestration/memory-policy.yaml` (optional; absent = DEFAULT_POLICY):

    schema_version: 1
    provider: file                 # "file" (FileMemoryProvider) | "tree" (HierarchicalMemoryProvider,
                                   # ADR-0012) | "fake" (in-memory, tests)
    tree:                          # optional, provider "tree" only; defaults shown
      beam_width: 3
      max_depth: 6
      max_children: 8
      max_visited: 64
      fallback: true               # global lexical (File) ranking when the beam finds nothing
    grant_ttl_seconds: 300
    scopes:                        # role -> scopes its grants cover; "default" for other roles
      default: [project]
      claude_lead: [project, research]
    destinations:                  # provider -> destinations (CLI providers) its sources may go to
      file: [claude, codex]        # "tree" uses the "file" list unless it has its own. After a
                                   # fallback the requested provider's list ∩ the actual one's applies
    seed:                          # catalog_from_docs policy for the first seed
      scope: [project]
      scope_by_kind: {knowledge: [research]}   # optional per-kind override
      trust: {}                    # optional {kind: trust}; default "observed", never user_decision

Unknown keys (also inside `tree`) are rejected. A provider that cannot be loaded (including bad
`tree` values) falls back to FileMemoryProvider (recorded); if that fails too, memory is
"unavailable" and that is recorded as missing evidence, never as an empty result.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from memory_interface import (
    AccessGrant, Budget, ContextLevel, IngestRequest, MemoryProviderError, Ref, RetrievalRequest,
    SnapshotRequest, Trust, WriteStatus,
)
from memory_interface.fake import FakeMemoryProvider
from semantic_memory import FileMemoryProvider, GitSourceError, catalog_from_docs
from semantic_memory.git_source import read_verified

from . import MaestroError
from . import store
from .context import CONTEXT_DIRS, git
from .artifacts import canonical_json, migrate, pretty_json, sha256, write_once

POLICY_PATH = Path("orchestration/memory-policy.yaml")
TREE_KEYS = ("beam_width", "max_depth", "max_children", "max_visited", "fallback", "fallback_on")
DEFAULT_POLICY = {
    "schema_version": 1,
    "provider": "file",
    "grant_ttl_seconds": 300,
    "scopes": {"default": ["project"]},
    # ponytail: the two lead CLIs already see the repo; agy (antigravity) gets nothing by default
    "destinations": {"file": ["claude", "codex"], "fake": ["claude", "codex"]},
    "seed": {"scope": ["project"]},
}
KINDS_L2 = ("decision", "handoff", "architectural", "knowledge", "episodic")
KINDS_L3 = KINDS_L2 + ("strategic",)
MAX_RESULTS = {"L2": 8, "L3": 20}
RUNTIME = "maestro-runtime"

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_projects (
  project_id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  approved_local_revision INTEGER NOT NULL,
  seeded_base_sha TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_outbox (
  key TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending', 'committed', 'failed')),
  ingest_request TEXT,
  receipt TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def _bad(msg):
    raise MaestroError(f"memory-policy.yaml: {msg}", code="invalid_memory_policy")


def _strlist(v, where):
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        _bad(f"{where} must be a list of strings")
    return v


def load_policy(root: Path) -> dict:
    path = root / POLICY_PATH
    if not path.is_file():
        return json.loads(json.dumps(DEFAULT_POLICY))
    try:
        doc = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError as e:
        _bad(f"not valid YAML: {e}")
    migrate(doc, "memory-policy.yaml", 1)
    if unknown := sorted(set(doc) - set(DEFAULT_POLICY) - {"tree"}):
        _bad(f"unknown keys {unknown}")
    policy = {**json.loads(json.dumps(DEFAULT_POLICY)), **doc}
    if not isinstance(policy["provider"], str):
        _bad("provider must be a string")
    ttl = policy["grant_ttl_seconds"]
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 1 <= ttl <= 3600:
        _bad("grant_ttl_seconds must be an int in 1..3600")
    for key in ("scopes", "destinations"):
        if not isinstance(policy[key], dict):
            _bad(f"{key} must be a mapping")
        for k, v in policy[key].items():
            _strlist(v, f"{key}.{k}")
    tree = policy.get("tree", {})
    if not isinstance(tree, dict) or set(tree) - set(TREE_KEYS):
        _bad(f"tree must be a mapping of {list(TREE_KEYS)}")
    for k, v in tree.items():  # ranges beyond >= 0 are the provider's (a bad one falls back to File)
        if k == "fallback" and not isinstance(v, bool):
            _bad("tree.fallback must be true or false")
        if k == "fallback_on" and v not in ("empty", "uncovered"):
            _bad("tree.fallback_on must be empty or uncovered")
        if k not in ("fallback", "fallback_on") and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
            _bad(f"tree.{k} must be an integer >= 0")
    seed = policy["seed"]
    if not isinstance(seed, dict) or set(seed) - {"scope", "scope_by_kind", "trust"}:
        _bad("seed allows only scope, scope_by_kind, trust")
    _strlist(seed.get("scope"), "seed.scope")
    for k, v in (seed.get("scope_by_kind") or {}).items():
        _strlist(v, f"seed.scope_by_kind.{k}")
    for k, v in (seed.get("trust") or {}).items():
        if v not in [t.value for t in Trust]:
            _bad(f"seed.trust.{k} is not a trust level")
    return policy


def destinations(policy: dict, provider_id: str) -> list:
    """Destinations sources of `provider_id` may go to. When it is a fallback for the requested
    provider, also only those the requested provider allows: a fallback never widens them."""
    d = policy["destinations"]

    def own(pid):
        return d.get(pid, d.get("file", []) if pid == "tree" else [])

    requested = own(policy["provider"])
    return [x for x in own(provider_id) if provider_id == policy["provider"] or x in requested]


def policy_hash(policy: dict) -> str:
    return sha256(canonical_json(policy))


def _seed_records(root: Path, base_sha: str, policy: dict, project_id: str, with_content: bool,
                  provider_id: str):
    seed = policy["seed"]
    records = catalog_from_docs(root, base_sha, {
        "scope": seed["scope"], "allowed_destinations": destinations(policy, provider_id),
        "trust": seed.get("trust") or {}, "project_id": project_id})
    for rec in records:
        rec["scope"] = list((seed.get("scope_by_kind") or {}).get(rec["kind"], rec["scope"]))
        rec.pop("provenance", None)
        if with_content:
            rec["content"] = read_verified(root, base_sha, rec["locator"], rec["sha256"])[1].decode("utf-8")
    return records


def load_provider(root: Path, project_id: str, base_sha: str, policy: dict | None = None):
    """Returns (provider | None, info). info: provider_id, fallback_reason, policy_hash.
    The fake is seeded from the repo at `base_sha` on construction (it is in-memory)."""
    policy = policy or load_policy(root)
    info = {"requested": policy["provider"], "provider_id": None, "fallback_reason": None,
            "policy_hash": policy_hash(policy)}
    state_dir = root / ".maestro" / "memory"
    try:
        if policy["provider"] == "fake":
            fixture = {"sources": _seed_records(root, base_sha, policy, project_id, True, "fake"), "links": []}
            provider = FakeMemoryProvider(fixture)
        elif policy["provider"] == "tree":
            from semantic_memory.hierarchical_provider import HierarchicalMemoryProvider  # lazy: File needs none
            provider = HierarchicalMemoryProvider({project_id: root}, state_dir, tree=policy.get("tree"))
        elif policy["provider"] == "file":
            provider = FileMemoryProvider({project_id: root}, state_dir)
        else:
            raise LookupError(f"unknown memory provider {policy['provider']!r}")
    except (ImportError, LookupError, OSError, sqlite3.Error, GitSourceError, MemoryProviderError, ValueError) as e:
        info["fallback_reason"] = f"{policy['provider']}: {type(e).__name__}: {e}"
        try:  # the approved fallback (spec 4.9)
            provider = FileMemoryProvider({project_id: root}, state_dir)
        except (OSError, sqlite3.Error, ValueError) as e2:
            info["fallback_reason"] += f"; file fallback failed: {type(e2).__name__}"
            return None, info
    info["provider_id"] = provider.provider_id
    return provider, info


def issue_grant(project_id: str, role: str, level: str, destination: str, policy: dict, *,
                job_id: str, actions=("get_snapshot", "retrieve"), scopes=None, kinds=None,
                now: datetime | None = None) -> AccessGrant:
    lvl = ContextLevel(level)
    if scopes is None:
        scopes = policy["scopes"].get(role, policy["scopes"].get("default", []))
    if kinds is None:
        kinds = KINDS_L3 if lvl.rank >= 3 else KINDS_L2
    expires = (now or datetime.now(timezone.utc)) + timedelta(seconds=policy["grant_ttl_seconds"])
    return AccessGrant(project_id=project_id, principal=role, job_id=job_id, role=role, level=lvl,
                       allowed_scopes=tuple(scopes), allowed_source_kinds=tuple(kinds),
                       destination=destination, allowed_actions=tuple(actions),
                       policy_hash=policy_hash(policy), expires_at=expires.isoformat())


def ensure_seeded(conn, root: Path, provider, project_id: str, base_sha: str, policy: dict) -> int:
    """Seed the provider from the repo at base_sha once per project; returns the approved
    local revision."""
    row = conn.execute("SELECT approved_local_revision FROM memory_projects WHERE project_id=?",
                       (project_id,)).fetchone()
    if row:
        return row[0]
    if isinstance(provider, FileMemoryProvider):
        try:
            rev = provider.seed(project_id, base_sha,
                                _seed_records(root, base_sha, policy, project_id, False, provider.provider_id))
        except MemoryProviderError as e:
            if "already seeded" not in str(e):
                raise
            # ponytail: catalog survived but our row did not; revisions after 1 need re-approval
            rev = 1
    else:  # the fake is seeded on construction
        rev = 1 if _seed_records(root, base_sha, policy, project_id, False, provider.provider_id) else 0
    with store.tx(conn):
        conn.execute("INSERT OR IGNORE INTO memory_projects VALUES (?,?,?,?,?)",
                     (project_id, provider.provider_id, rev, base_sha, store.now()))
    return conn.execute("SELECT approved_local_revision FROM memory_projects WHERE project_id=?",
                        (project_id,)).fetchone()[0]


def take_snapshot(conn, root: Path, run_id: str, *, version: int = 1, provider=None, info=None,
                  policy: dict | None = None) -> dict:
    """Pin memory to the run's base_sha and record `memory-snapshot-v{version}.json` (write-once).
    Provider failure is recorded as status "unavailable" with the reason."""
    rel = f"memory-snapshot-v{version}.json"
    run_dir = root / ".maestro" / "runs" / run_id
    if store.artifact_sha(conn, run_id, rel):
        return json.loads((run_dir / rel).read_bytes())
    run = store.get_run(conn, run_id)
    policy = policy or load_policy(root)
    if provider is None:
        provider, info = load_provider(root, run["project_id"], run["base_sha"], policy)
    info = info or {"provider_id": provider.provider_id, "fallback_reason": None}
    rec = {"schema_version": 1, "run_id": run_id, "version": version, "project_id": run["project_id"],
           "base_sha": run["base_sha"], "policy_hash": policy_hash(policy),
           "provider_id": info["provider_id"], "fallback_reason": info["fallback_reason"],
           "status": "unavailable", "snapshot": None}
    if provider is not None:
        try:
            rev = ensure_seeded(conn, root, provider, run["project_id"], run["base_sha"], policy)
            grant = issue_grant(run["project_id"], RUNTIME, "L3", "local", policy, job_id=run_id,
                                actions=("get_snapshot",))
            snap = provider.get_snapshot(SnapshotRequest(run["project_id"], run["base_sha"], rev), grant)
            rec.update(status="ready", snapshot=snap.to_dict(), approved_local_revision=rev)
        except (OSError, sqlite3.Error, GitSourceError, MemoryProviderError) as e:
            rec["fallback_reason"] = (rec["fallback_reason"] or "") + f"snapshot failed: {type(e).__name__}"
    data = pretty_json(rec)
    with store.tx(conn):
        digest, created = write_once(run_dir / rel, data)
        store.record_artifact(conn, run_id, rel, digest)
        if created:
            store.append_event(conn, run_id, "memory_snapshot_taken",
                               {"path": rel, "sha256": digest, "status": rec["status"],
                                "snapshot_id": (rec["snapshot"] or {}).get("snapshot_id"),
                                "fallback_reason": rec["fallback_reason"]})
    return rec


def retrieve(root: Path, provider, snapshot: dict, *, role: str, level: str, destination: str,
             run_id: str, task_id: str, job_id: str, purpose: str, query: str = "",
             required_refs=(), max_tokens: int = 8000, policy: dict | None = None) -> dict:
    """Memory items for a packet. L0/L1: only `required_refs` (no ranked retrieval).
    From L2 the context bundle already carries every decision and handoff, so those take none of the
    ranked slots or tokens: the provider is asked for that many more, and the caps apply to the rest.
    Returned item content is read from Git at the snapshot's base_sha and hash-checked."""
    policy = policy or load_policy(root)
    lvl = ContextLevel(level)
    out = {"status": "skipped", "items": [], "required_missing": [], "fallback_reason": None,
           "snapshot_id": (snapshot.get("snapshot") or {}).get("snapshot_id"),
           "provider_id": snapshot.get("provider_id"), "policy_hash": policy_hash(policy),
           "retrieval_scope": None, "notes": []}
    if lvl.rank < 2 and query:
        out["notes"].append("ranked retrieval blocked below L2")
        query = ""
    if not query and not required_refs:
        return out
    if snapshot.get("status") != "ready" or provider is None:
        return {**out, "status": "unavailable", "required_missing": list(required_refs),
                "fallback_reason": snapshot.get("fallback_reason") or "memory provider unavailable"}
    # the snapshot's provider AND the one serving this request must allow it: a provider change after
    # the snapshot (e.g. tree failed to load, File serves) never widens destinations
    if (destination not in destinations(policy, snapshot["provider_id"])
            or destination not in destinations(policy, provider.provider_id)):
        return {**out, "status": "denied", "required_missing": list(required_refs),
                "fallback_reason": f"destination {destination!r} not allowed for this provider"}
    grant = issue_grant(snapshot["project_id"], role, level, destination, policy, job_id=job_id,
                        actions=("retrieve",))
    out["retrieval_scope"] = {"level": level, "scopes": list(grant.allowed_scopes),
                              "kinds": list(grant.allowed_source_kinds),
                              "max_results": MAX_RESULTS.get(level, len(required_refs))}
    cap, bundled = max(1, out["retrieval_scope"]["max_results"]), {}
    if lvl.rank >= 2:
        for rec in filter(None, git(root, "ls-tree", "-l", "-z", snapshot["base_sha"], "--",
                                    *(f"{d}/" for d in CONTEXT_DIRS)).split("\0")):
            head, path = rec.split("\t", 1)
            if path.endswith(".md") and head.split()[1] == "blob":
                bundled[path] = int(head.split()[3]) // 4 + 1  # tokens as the provider estimates them, or more
    request = RetrievalRequest(
        project_id=snapshot["project_id"], run_id=run_id, task_id=task_id,
        snapshot_id=out["snapshot_id"], purpose=purpose, query=query,
        required_refs=tuple(required_refs), scope=grant.allowed_scopes, context_level=lvl,
        budget=Budget(max_nodes=50, max_results=cap + len(bundled),
                      max_tokens=max_tokens + sum(bundled.values()), max_model_calls=0, max_elapsed_ms=10000),
        request_id=sha256(canonical_json([run_id, task_id, job_id, purpose, query, list(required_refs)]))[:16])
    try:
        result = provider.retrieve(request, grant)
    except (OSError, sqlite3.Error, GitSourceError) as e:
        return {**out, "status": "unavailable", "required_missing": list(required_refs),
                "fallback_reason": f"retrieve failed: {type(e).__name__}"}
    out.update(status=result.status.value, required_missing=list(result.required_missing),
               fallback_reason=result.fallback_reason, trace_ref=result.trace_ref)
    if result.status.value == "unavailable":
        out["required_missing"] = list(required_refs)
        return out
    required_ids = {r.partition("@")[0] for r in required_refs}
    slots = tokens = 0
    for ref in result.refs:
        if ref.locator not in bundled:
            estimate = ref.token_estimate or 0
            if ref.source_id not in required_ids and (slots >= cap or tokens + estimate > max_tokens):
                out["status"] = "partial"
                out["notes"].append(f"{ref.source_id}: dropped by the retrieval budget")
                continue
            slots, tokens = slots + 1, tokens + estimate
        try:
            text = read_verified(root, snapshot["base_sha"], ref.locator, ref.sha256)[1].decode("utf-8")
        except (GitSourceError, UnicodeDecodeError):
            # ponytail: bytes are read at the run's base_sha; a source catalogued from another
            # commit and since changed is reported missing rather than looked up elsewhere
            if ref.source_id in required_ids:
                out["required_missing"].append(ref.source_id)
            out["notes"].append(f"{ref.source_id}: bytes not verifiable at base_sha")
            continue
        out["items"].append({"source_id": ref.source_id, "revision": ref.revision, "locator": ref.locator,
                             "sha256": ref.sha256, "trust": ref.trust.value, "reason": ref.reason,
                             "mandatory": ref.source_id in required_ids, "content": text})
    return out


# -- Memory Update Proposal outbox ------------------------------------------------------
PROPOSAL_KEYS = ("source_id", "revision", "kind", "title", "locator", "sha256", "scope",
                 "allowed_destinations", "source_commit", "reason")


def propose(conn, root: Path, run_id: str, proposal: dict) -> dict:
    """Record a Memory Update Proposal as pending (idempotent by key) and freeze
    `memory-proposals/<key>.json`. trust defaults to "hypothesis"."""
    if missing := [k for k in PROPOSAL_KEYS if k not in proposal]:
        raise MaestroError(f"proposal missing {missing}", code="invalid_proposal")
    if unknown := sorted(set(proposal) - set(PROPOSAL_KEYS) - {"trust", "idempotency_key"}):
        raise MaestroError(f"proposal has unknown keys {unknown}", code="invalid_proposal")
    payload = {"trust": Trust.HYPOTHESIS.value, **{k: v for k, v in proposal.items() if k != "idempotency_key"}}
    Trust(payload["trust"])
    digest = sha256(canonical_json(payload))
    key = proposal.get("idempotency_key") or "mup-" + digest[:20]
    run = store.get_run(conn, run_id)
    rel = f"memory-proposals/{key}.json"
    with store.tx(conn):
        row = conn.execute("SELECT payload_sha256, state FROM memory_outbox WHERE key=?", (key,)).fetchone()
        if row:
            if row["payload_sha256"] != digest:
                raise MaestroError(f"proposal key {key} reused with different content", code="proposal_conflict")
            return {"key": key, "state": row["state"], "created": False}
        file_sha, _ = write_once(root / ".maestro" / "runs" / run_id / rel,
                                 pretty_json({"schema_version": 1, "key": key, "payload": payload}))
        store.record_artifact(conn, run_id, rel, file_sha)
        ts = store.now()
        conn.execute("INSERT INTO memory_outbox (key, project_id, run_id, payload, payload_sha256, state,"
                     " created_at, updated_at) VALUES (?,?,?,?,?,'pending',?,?)",
                     (key, run["project_id"], run_id, json.dumps(payload, ensure_ascii=False), digest, ts, ts))
        store.append_event(conn, run_id, "memory_proposal_recorded", {"key": key, "path": rel})
    return {"key": key, "state": "pending", "created": True}


def flush_outbox(conn, root: Path, provider, project_id: str, policy: dict | None = None,
                 approval_ref: str | None = None) -> list[dict]:
    """Ingest pending proposals whose source commit exists and holds the proposed bytes.
    Provider exceptions leave the row pending (retry reuses the same ingest request, so the
    provider's idempotency replays instead of ingesting twice); rejections mark it failed."""
    policy = policy or load_policy(root)
    out = []
    rows = conn.execute("SELECT * FROM memory_outbox WHERE project_id=? AND state='pending' ORDER BY created_at, key",
                        (project_id,)).fetchall()
    for row in rows:
        key, p = row["key"], json.loads(row["payload"])

        def mark(state, error=None, receipt=None, request=None):
            with store.tx(conn):
                conn.execute("UPDATE memory_outbox SET state=?, last_error=?, receipt=COALESCE(?, receipt),"
                             " ingest_request=COALESCE(?, ingest_request), attempts=attempts+1, updated_at=?"
                             " WHERE key=?", (state, error, receipt, request, store.now(), key))
            out.append({"key": key, "state": state, "error": error})

        try:
            commit, data = read_verified(root, p["source_commit"], p["locator"], p["sha256"])
        except GitSourceError:
            mark("pending", "source_commit_missing_or_bytes_mismatch")
            continue
        record = {"project_id": project_id, "status": "active",
                  **{k: p[k] for k in ("source_id", "revision", "kind", "title", "locator", "sha256",
                                       "trust", "scope", "allowed_destinations")}}
        if row["ingest_request"]:
            request = IngestRequest.from_dict(json.loads(row["ingest_request"]))
        else:
            rev = conn.execute("SELECT approved_local_revision FROM memory_projects WHERE project_id=?",
                               (project_id,)).fetchone()
            ref = Ref(source_id=p["source_id"], revision=p["revision"], sha256=p["sha256"],
                      locator=p["locator"], trust=Trust(p["trust"]))
            request = IngestRequest(project_id=project_id, source_refs=(ref,), scope=tuple(p["scope"]),
                                    expected_revision=rev[0] if rev else 0, idempotency_key=key,
                                    source_commit=commit, approval_ref=approval_ref)
        req_json = json.dumps(request.to_dict())
        grant = issue_grant(project_id, RUNTIME, "L3", "local", policy, job_id=key, actions=("ingest",),
                            scopes=p["scope"], kinds=(p["kind"],))
        try:
            if provider.provider_id in ("file", "tree"):
                provider.stage(record, commit)
            else:
                provider.stage({**record, "content": data.decode("utf-8")})
            receipt = provider.ingest(request, grant)
        except Exception as e:  # noqa: BLE001 - any provider failure leaves the row pending
            mark("pending", f"provider_error: {type(e).__name__}", request=req_json)
            continue
        if receipt.status in (WriteStatus.APPLIED, WriteStatus.ALREADY_APPLIED):
            mark("committed", None, json.dumps(receipt.to_dict()), req_json)
            with store.tx(conn):
                conn.execute("UPDATE memory_projects SET approved_local_revision=MAX(approved_local_revision, ?),"
                             " updated_at=? WHERE project_id=?", (receipt.source_revision, store.now(), project_id))
        else:
            mark("failed", receipt.error_code, json.dumps(receipt.to_dict()), req_json)
    return out
