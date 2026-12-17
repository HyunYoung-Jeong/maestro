import json
import sqlite3
from datetime import datetime, timezone

import pytest

from maestro import MaestroError, memory_bridge as mb, packets
from maestro.artifacts import sha256
from semantic_memory import FileMemoryProvider

from fixtures.p4_ctx.helpers import DEC, make_run

CFG = {"token_budget": 50000, "canaries": []}


def provider_for(repo, snap):
    return mb.load_provider(repo.root, snap["project_id"], snap["base_sha"])


def get(repo, snap, run_id, *, role="claude_lead", level="L2", query="retry review", provider=None, **kw):
    if provider is None:
        provider, _ = provider_for(repo, snap)
    return mb.retrieve(repo.root, provider, snap, role=role, level=level, destination=kw.pop("destination", "codex"),
                       run_id=run_id, task_id="T-1", job_id="j1", purpose="review", query=query, **kw)


def ids(result):
    return {i["source_id"] for i in result["items"]}


def test_policy_defaults_and_validation(repo):
    assert mb.load_policy(repo.root) == mb.DEFAULT_POLICY
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nbogus: 1\n")
    with pytest.raises(MaestroError) as e:
        mb.load_policy(repo.root)
    assert e.value.code == "invalid_memory_policy"
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nprovider: weaviate\n")
    provider, info = mb.load_provider(repo.root, "p", "HEAD")
    assert isinstance(provider, FileMemoryProvider) and "weaviate" in info["fallback_reason"]


def test_snapshot_at_draft_pinned_to_base_sha(repo):
    run_id, conn, snap = make_run(repo)
    assert snap["status"] == "ready" and snap["snapshot"]["base_sha"] == snap["base_sha"]
    assert snap["provider_id"] == "file" and snap["fallback_reason"] is None
    run_file = repo.root / ".maestro" / "runs" / run_id / "memory-snapshot-v1.json"
    before = run_file.read_bytes()
    old = get(repo, snap, run_id)
    # a later commit changes the knowledge doc; the pinned snapshot still serves base_sha bytes
    repo.write("docs/memory/knowledge/retry.md", "# Retry\nretry review CHANGED\n")
    repo.commit("docs/memory/knowledge/retry.md")
    assert mb.take_snapshot(conn, repo.root, run_id) == snap and run_file.read_bytes() == before
    new = get(repo, snap, run_id)
    assert new["items"] == old["items"] and "CHANGED" not in json.dumps(new)


def test_grant_scoping_and_destinations(repo):
    run_id, conn, snap = make_run(repo)
    lead = get(repo, snap, run_id, role="claude_lead")
    reviewer = get(repo, snap, run_id, role="codex_reviewer")
    assert "memory/knowledge/retry" in ids(lead)          # research scope
    assert "memory/knowledge/retry" not in ids(reviewer)  # default scope only
    assert lead["retrieval_scope"]["scopes"] == ["project", "research"]
    g = mb.issue_grant("p", "codex_reviewer", "L1", "codex", mb.load_policy(repo.root), job_id="j")
    assert g.allowed_scopes == ("project",) and g.level.value == "L1"
    assert 0 < (datetime.fromisoformat(g.expires_at) - datetime.now(timezone.utc)).total_seconds() <= 120
    denied = get(repo, snap, run_id, destination="antigravity", required_refs=[DEC])
    assert denied["status"] == "denied" and denied["required_missing"] == [DEC] and denied["items"] == []


def test_l0_l1_retrieval_blocked_except_mandatory(repo):
    run_id, conn, snap = make_run(repo)
    for level in ("L0", "L1"):
        r = get(repo, snap, run_id, level=level)
        assert r["status"] == "skipped" and r["items"] == []
        r = get(repo, snap, run_id, level=level, required_refs=[DEC])
        assert ids(r) == {DEC} and r["items"][0]["mandatory"]
        p = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="r", level=level,
                                 destination="codex", memory=r, config=CFG)
        assert f"memory/docs/decisions/{DEC}.md" in {i["path"] for i in p["items"]}
    missing = get(repo, snap, run_id, level="L1", required_refs=["D-nope"])
    p = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="r", level="L1",
                             destination="codex", memory=missing, config=CFG)
    assert p["status"] == "blocked" and {"ref": "memory:D-nope", "reason": "required_ref_missing"} in p["missing"]


def test_provider_unavailable_is_recorded_not_empty(repo):
    (repo.root / ".maestro").mkdir()
    (repo.root / ".maestro" / "memory").write_text("not a directory")
    run_id, conn, snap = make_run(repo)
    assert snap["status"] == "unavailable" and snap["snapshot"] is None and snap["fallback_reason"]
    r = mb.retrieve(repo.root, None, snap, role="claude_lead", level="L2", destination="codex", run_id=run_id,
                   task_id="T-1", job_id="j", purpose="p", query="retry")
    assert r["status"] == "unavailable" and r["fallback_reason"]
    p = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="r", level="L2",
                             destination="codex", memory=r, config=CFG)
    assert p["status"] == "ready" and p["missing_evidence"] is True
    assert p["memory"]["status"] == "unavailable"
    assert any(e["ref"] == "memory" and e["reason"].startswith("memory_unavailable") for e in p["excluded"])


def test_corrupt_index_is_unavailable(repo):
    run_id, conn, snap = make_run(repo)
    provider, _ = provider_for(repo, snap)
    provider.close()
    (repo.root / ".maestro" / "memory" / "index.sqlite3").write_bytes(b"garbage" * 100)
    for suffix in ("-wal", "-shm"):
        (repo.root / ".maestro" / "memory" / f"index.sqlite3{suffix}").unlink(missing_ok=True)
    r = get(repo, snap, run_id)
    assert r["status"] == "unavailable" and r["items"] == [] and r["fallback_reason"]


def test_fake_provider_by_name(repo):
    run_id, conn, _ = make_run(repo, snapshot=False)
    repo.write("orchestration/memory-policy.yaml",
               (repo.root / "orchestration/memory-policy.yaml").read_text().replace("provider: file", "provider: fake"))
    policy = mb.load_policy(repo.root)
    run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    provider, info = mb.load_provider(repo.root, run["project_id"], run["base_sha"], policy)
    assert info["provider_id"] == "fake" and info["fallback_reason"] is None
    snap = mb.take_snapshot(conn, repo.root, run_id, provider=provider, info=info, policy=policy)
    assert snap["status"] == "ready"
    assert DEC in ids(get(repo, snap, run_id, provider=provider, required_refs=[DEC], policy=policy))


def _catalog_count(repo, source_id):
    db = sqlite3.connect(repo.root / ".maestro" / "memory" / "catalog.sqlite3")
    try:
        return (db.execute("SELECT COUNT(*) FROM source_revisions WHERE source_id=?", (source_id,)).fetchone()[0],
                db.execute("SELECT local_revision FROM projects").fetchone()[0])
    finally:
        db.close()


def _proposal(text, **kw):
    return {"source_id": "memory/lessons/resume", "revision": 1, "kind": "episodic", "title": "Resume lesson",
            "locator": "docs/memory/lessons/resume.md", "sha256": sha256(text.encode()), "scope": ["project"],
            "allowed_destinations": ["claude", "codex"], "source_commit": "HEAD", "reason": "learned in P4", **kw}


def test_proposal_outbox_waits_for_commit_and_is_idempotent(repo):
    run_id, conn, snap = make_run(repo)
    text = "# Resume lesson\nAlways check the job id first.\n"
    first = mb.propose(conn, repo.root, run_id, _proposal(text))
    assert first["state"] == "pending" and first["created"]
    again = mb.propose(conn, repo.root, run_id, _proposal(text))
    assert again == {"key": first["key"], "state": "pending", "created": False}
    with pytest.raises(MaestroError):
        mb.propose(conn, repo.root, run_id, _proposal(text, reason="other", idempotency_key=first["key"]))
    provider, _ = provider_for(repo, snap)
    # source not committed yet -> stays pending, nothing ingested
    out = mb.flush_outbox(conn, repo.root, provider, snap["project_id"])
    assert out == [{"key": first["key"], "state": "pending", "error": "source_commit_missing_or_bytes_mismatch"}]
    assert _catalog_count(repo, "memory/lessons/resume")[0] == 0
    repo.write("docs/memory/lessons/resume.md", text)
    repo.commit("docs/memory/lessons/resume.md")
    out = mb.flush_outbox(conn, repo.root, provider, snap["project_id"])
    assert out[0]["state"] == "committed"
    assert _catalog_count(repo, "memory/lessons/resume") == (1, 2)
    assert mb.flush_outbox(conn, repo.root, provider, snap["project_id"]) == []
    assert conn.execute("SELECT approved_local_revision FROM memory_projects").fetchone()[0] == 2
    assert (repo.root / ".maestro" / "runs" / run_id / "memory-proposals" / f"{first['key']}.json").is_file()


class CrashAfterIngest:
    """Wraps a provider: the ingest really happens, then the process 'crashes'."""

    def __init__(self, inner):
        self.inner, self.provider_id = inner, inner.provider_id

    def stage(self, *a):
        return self.inner.stage(*a)

    def ingest(self, request, grant):
        self.inner.ingest(request, grant)
        raise RuntimeError("simulated crash after ingest")


def test_retry_after_failure_ingests_once(repo):
    run_id, conn, snap = make_run(repo)
    text = "# Resume lesson\nretry once\n"
    repo.write("docs/memory/lessons/resume.md", text)
    repo.commit("docs/memory/lessons/resume.md")
    key = mb.propose(conn, repo.root, run_id, _proposal(text))["key"]
    real, _ = provider_for(repo, snap)
    out = mb.flush_outbox(conn, repo.root, CrashAfterIngest(real), snap["project_id"])
    assert out[0]["state"] == "pending" and "RuntimeError" in out[0]["error"]
    assert _catalog_count(repo, "memory/lessons/resume") == (1, 2)
    out = mb.flush_outbox(conn, repo.root, real, snap["project_id"])
    assert out[0]["state"] == "committed"
    assert _catalog_count(repo, "memory/lessons/resume") == (1, 2)  # exactly one ingest
    row = conn.execute("SELECT * FROM memory_outbox WHERE key=?", (key,)).fetchone()
    assert row["attempts"] == 2 and json.loads(row["receipt"])["status"] == "already_applied"


def test_rejected_proposal_fails(repo):
    run_id, conn, snap = make_run(repo)
    text = "# Lesson\nx\n"
    repo.write("docs/memory/lessons/resume.md", text)
    repo.commit("docs/memory/lessons/resume.md")
    mb.propose(conn, repo.root, run_id, _proposal(text, trust="user_decision"))
    provider, _ = provider_for(repo, snap)
    out = mb.flush_outbox(conn, repo.root, provider, snap["project_id"])
    assert out[0]["state"] == "failed" and out[0]["error"] == "approval_required"


def test_tree_provider_by_name_snapshot_and_packet(repo):
    from fixtures.p4_ctx.helpers import HERE
    policy_yaml = (HERE / "memory-policy.yaml").read_text().replace(
        "provider: file", "provider: tree\ntree: {beam_width: 2, max_children: 4}")
    run_id, conn, snap = make_run(repo, policy=False, extra_docs={"orchestration/memory-policy.yaml": policy_yaml})
    assert snap["status"] == "ready" and snap["provider_id"] == "tree" and snap["fallback_reason"] is None
    assert ":tree1:w2:d6:c4:" in snap["snapshot"]["index_version"]
    r = get(repo, snap, run_id)  # destinations has no "tree" entry: the "file" list applies
    assert r["status"] in ("complete", "partial") and "memory/knowledge/retry" in ids(r)
    p = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="r", level="L2",
                             destination="codex", memory=r, config=CFG)
    assert "memory/docs/memory/knowledge/retry.md" in {i["path"] for i in p["items"]}


def test_tree_policy_validation_and_fallback(repo):
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nprovider: tree\ntree: {bogus: 1}\n")
    with pytest.raises(MaestroError) as e:
        mb.load_policy(repo.root)
    assert e.value.code == "invalid_memory_policy"
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nprovider: tree\ntree: {beam_width: 0}\n")
    provider, info = mb.load_provider(repo.root, "p", "HEAD")
    assert isinstance(provider, FileMemoryProvider) and info["provider_id"] == "file"
    assert "tree: ValueError" in info["fallback_reason"]


def test_fallback_never_widens_destinations(repo):
    """Finding 3: a bad tree setting falls back to File, under tree's (empty) destination list."""
    policy_yaml = ("schema_version: 1\nprovider: tree\ntree: {beam_width: 0}\n"
                   "scopes: {default: [project], claude_lead: [project, research]}\n"
                   "destinations: {tree: [], file: [codex]}\nseed: {scope: [project]}\n")
    run_id, conn, snap = make_run(repo, policy=False, extra_docs={"orchestration/memory-policy.yaml": policy_yaml})
    assert snap["status"] == "ready" and snap["provider_id"] == "file" and "tree: ValueError" in snap["fallback_reason"]
    r = get(repo, snap, run_id, destination="codex")
    assert r["status"] == "denied" and not r["items"]
    provider, _ = provider_for(repo, snap)
    state = provider._state(snap["project_id"], snap["snapshot"]["local_revision"])
    assert state and all(rec["allowed_destinations"] == [] for rec in state.values())  # seeding too
    policy = mb.load_policy(repo.root)
    assert mb.destinations(policy, "tree") == [] and mb.destinations(policy, "file") == []
    assert mb.destinations({**policy, "provider": "file"}, "file") == ["codex"]


def test_tree_import_failure_falls_back_to_file(repo, monkeypatch):
    """Finding 14: the tree module is imported lazily; failing to import it is a recorded fallback."""
    import sys
    monkeypatch.setitem(sys.modules, "semantic_memory.hierarchical_provider", None)
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nprovider: tree\n")
    provider, info = mb.load_provider(repo.root, "p", "HEAD")
    assert type(provider) is FileMemoryProvider and info["provider_id"] == "file"
    assert "tree: ModuleNotFoundError" in info["fallback_reason"]  # an ImportError subclass


@pytest.mark.parametrize("value", ["2026-01-01", "1.5", "-1", "true", "'3'"])
def test_tree_values_are_typed(repo, value):
    """Finding 18: non-integer (e.g. a YAML date) tree values are a policy error, not a hashing crash."""
    repo.write("orchestration/memory-policy.yaml", f"schema_version: 1\nprovider: tree\ntree: {{max_depth: {value}}}\n")
    with pytest.raises(MaestroError) as e:
        mb.load_policy(repo.root)
    assert e.value.code == "invalid_memory_policy"
    repo.write("orchestration/memory-policy.yaml", "schema_version: 1\nprovider: tree\ntree: {fallback: 1}\n")
    with pytest.raises(MaestroError):
        mb.load_policy(repo.root)


def test_provider_change_after_the_snapshot_never_widens_destinations(repo):
    """A snapshot taken by the tree provider, served later by File (e.g. the tree failed to load):
    the destination must be allowed for the snapshot's provider AND the serving one, also for
    required-only (L0/L1) retrieval that needs no ranking."""
    policy_yaml = ("schema_version: 1\nprovider: tree\n"
                   "scopes: {default: [project], claude_lead: [project, research]}\n"
                   "destinations: {tree: [codex], file: []}\nseed: {scope: [project]}\n")
    run_id, conn, snap = make_run(repo, policy=False, extra_docs={"orchestration/memory-policy.yaml": policy_yaml})
    assert snap["status"] == "ready" and snap["provider_id"] == "tree"
    tree, _ = provider_for(repo, snap)
    allowed = get(repo, snap, run_id, provider=tree, level="L1", query="", required_refs=[DEC])
    assert allowed["status"] == "complete" and DEC in ids(allowed)
    file_provider = FileMemoryProvider({snap["project_id"]: repo.root}, repo.root / ".maestro" / "memory")
    r = get(repo, snap, run_id, provider=file_provider, level="L1", query="", required_refs=[DEC])
    assert r["status"] == "denied" and not r["items"] and "not allowed" in r["fallback_reason"]
