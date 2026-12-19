import json
import os

import pytest

from maestro import MaestroError, memory_bridge, packets
from maestro.artifacts import sha256

from fixtures.p4_ctx.helpers import DEC, canary, make_candidate, make_run, pem_header


def build(repo, conn, run_id, level, **kw):
    kw.setdefault("config", {"token_budget": 50000, "canaries": []})
    return packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="codex_reviewer",
                                level=level, destination="codex", **kw)


def paths(packet):
    return {i["path"] for i in packet["items"]}


def mem(repo, snap, run_id, level, **kw):
    provider, _ = memory_bridge.load_provider(repo.root, snap["project_id"], snap["base_sha"])
    return memory_bridge.retrieve(repo.root, provider, snap, role="claude_lead", level=level,
                                  destination="codex", run_id=run_id, task_id="T-1", job_id="j1",
                                  purpose="review", query="retry review", **kw)


def test_levels_differ_and_constraints_always_present(repo, tmp_path):
    run_id, conn, snap = make_run(repo)
    cand = make_candidate(tmp_path)
    p0 = build(repo, conn, run_id, "L0", candidate=cand, memory=mem(repo, snap, run_id, "L0"))
    p1 = build(repo, conn, run_id, "L1", candidate=cand, memory=mem(repo, snap, run_id, "L1"))
    p2 = build(repo, conn, run_id, "L2", candidate=cand, memory=mem(repo, snap, run_id, "L2"))
    for p in (p0, p1, p2):
        assert p["status"] == "ready" and p["instructions"] == packets.INSTRUCTIONS
        req = json.loads(next(i["content"] for i in p["items"] if i["path"] == "requirements.json"))
        assert req["constraints"] == ["Preserve existing run records."] and req["acceptance"][0]["id"] == "AC-1"
        assert {"request.md", "candidate/change.diff", "candidate/files/src/resume.py"} <= paths(p)
        excluded = {e["ref"]: e["reason"] for e in p["excluded"]}
        assert excluded["candidate:.env"] == "secret_file_name"
        assert excluded["candidate:AGENTS.md"] == "instruction_file"
        assert excluded["candidate:src/link.py"] == "symlink"
        assert p["token_estimate"]["label"] == "estimate" and p["token_estimate"]["method"] == "chars/4"
        for it in p["items"]:
            assert {"path", "ref", "sha256", "base_sha", "versions", "provenance", "trust", "allowed_roles",
                    "destination", "reason"} <= set(it)
    # L0: no decisions, handoffs, author claims, evidence, interfaces or retrieved memory
    assert not any(x.startswith(("context/", "memory/", "evidence/")) for x in paths(p0))
    assert {"interfaces.json", "task-decisions.json", "candidate/author-claims.md"}.isdisjoint(paths(p0))
    assert any(e["reason"] == "author_claims_excluded_at_L0" for e in p0["excluded"])
    # L1 adds interfaces, claims and validation evidence; still no decisions/handoffs/memory
    assert {"interfaces.json", "candidate/author-claims.md", "evidence/tests.json"} <= paths(p1)
    assert not any(x.startswith(("context/", "memory/")) for x in paths(p1))
    m1 = mem(repo, snap, run_id, "L1")
    assert m1["status"] == "skipped" and m1["items"] == [] and "ranked retrieval blocked below L2" in m1["notes"]
    # L2 adds the brief's decision (mandatory), the handoff and memory retrieval
    assert {f"context/docs/decisions/{DEC}.md", "context/docs/handoffs/resume.md",
            "task-decisions.json", "memory/docs/memory/knowledge/retry.md"} <= paths(p2)
    dec = next(i for i in p2["items"] if i["path"] == f"context/docs/decisions/{DEC}.md")
    assert dec["mandatory"] and dec["trust"] == "observed"
    assert len({p0["packet_id"], p1["packet_id"], p2["packet_id"]}) == 3


def test_missing_mandatory_blocks(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    out = packets.build_packet(conn, repo.root, run_id, task_id="T-9", role="r", level="L1",
                               destination="codex", config={"token_budget": 50000, "canaries": []})
    assert out["status"] == "blocked" and out["code"] == "missing_mandatory"
    assert {"ref": "plan-v1.json#T-9", "reason": "unknown_task"} in out["missing"]
    # a tampered frozen request is missing, never silently dropped
    req = repo.root / ".maestro" / "runs" / run_id / "request.md"
    req.write_bytes(b"something else\n")
    out = build(repo, conn, run_id, "L0")
    assert out["status"] == "blocked" and {"ref": "request.md", "reason": "hash_mismatch"} in out["missing"]
    assert not (repo.root / ".maestro" / "runs" / run_id / "packets").exists()
    # a candidate file that disappeared is a missing mandatory item
    req.write_bytes(b"Resume the run after a crash.\n")
    cand = make_candidate(tmp_path)
    cand["files"].append("src/gone.py")
    out = build(repo, conn, run_id, "L1", candidate=cand)
    assert out["code"] == "missing_mandatory" and out["missing"][0]["ref"] == "candidate:src/gone.py"


def test_unsubmitted_run_blocks(repo):
    run_id = repo.flow("new")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    from maestro import store
    conn = store.connect(repo.root / ".maestro")
    out = build(repo, conn, run_id, "L0")
    assert out["status"] == "blocked" and out["missing"][0]["reason"] == "run_not_submitted"


def test_secret_canary_never_reaches_packet_or_dir(repo, tmp_path):
    c = canary()
    run_id, conn, snap = make_run(repo, extra_docs={
        "docs/handoffs/leak.md": f"# Leak\nretry review token {c}\n",
        "docs/memory/knowledge/leak.md": f"# Leak\nretry review {c}\n"})
    cfg = {"token_budget": 50000, "canaries": [c]}
    cand = make_candidate(tmp_path, secret_env=c)
    for level in packets.LEVELS:
        p = build(repo, conn, run_id, level, candidate=cand, config=cfg, memory=mem(repo, snap, run_id, level))
        assert p["status"] == "ready"
        assert c not in json.dumps(p)
        dest = tmp_path / f"mat-{level}"
        packets.materialize(p, dest)
        for dirpath, _, names in os.walk(dest):
            for n in names:
                assert c not in open(os.path.join(dirpath, n)).read()
        if level in ("L2", "L3"):
            reasons = {e["ref"]: e["reason"] for e in p["excluded"]}
            assert reasons["context-v1.json#docs/handoffs/leak.md"] == "secret_pattern"
    for f in (repo.root / ".maestro" / "runs" / run_id / "packets").iterdir():
        assert c not in f.read_text()
    # a secret inside a changed candidate file stops the packet (the change itself is not sendable)
    leaky = make_candidate(tmp_path / "b", files={"src/resume.py": f"KEY = '{c}'\n"})
    out = build(repo, conn, run_id, "L1", candidate=leaky, config=cfg)
    assert out["status"] == "blocked" and out["code"] == "secret_detected" and c not in json.dumps(out)
    assert {"path": "candidate/change.diff", "ref": "candidate:diff"} in out["secrets"]


def test_secret_in_request_blocks_without_echo(repo):
    secret = pem_header() + "\nMIIEabc\n"
    run_id, conn, _ = make_run(repo, request=f"Fix login. Key:\n{secret}".encode())
    out = build(repo, conn, run_id, "L0")
    assert out == {"status": "blocked", "code": "secret_detected", "run_id": run_id, "task_id": "T-1",
                   "role": "codex_reviewer", "level": "L0", "destination": "codex",
                   "secrets": [{"path": "request.md", "ref": "request.md"}], "missing": []}
    assert "MIIEabc" not in json.dumps(out) and "PRIVATE KEY" not in json.dumps(out)


def test_diff_touching_secret_file_blocks(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    cand = make_candidate(tmp_path)
    cand["diff"] += "diff --git a/.env.local b/.env.local\n+++ b/.env.local\n+X=1\n"
    cand["paths"].append(".env.local")
    out = build(repo, conn, run_id, "L1", candidate=cand)
    assert out["code"] == "secret_detected" and out["secrets"][0]["path"] == ".env.local"


def test_packet_id_is_content_derived_and_write_once(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    cand = make_candidate(tmp_path)
    a = build(repo, conn, run_id, "L1", candidate=cand)
    path = repo.root / ".maestro" / "runs" / run_id / "packets" / f"{a['packet_id']}.json"
    before = path.read_bytes()
    b = build(repo, conn, run_id, "L1", candidate=cand)
    assert a == b and path.read_bytes() == before
    cand["diff"] += "+one more line\n"
    c = build(repo, conn, run_id, "L1", candidate=cand)
    assert c["packet_id"] != a["packet_id"] and path.read_bytes() == before
    assert packets.load_packet(conn, repo.root, run_id, a["packet_id"]) == a
    events = conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='packet_built'",
                          (run_id,)).fetchone()[0]
    assert events == 2


def test_budget(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    out = build(repo, conn, run_id, "L2", config={"token_budget": 50, "canaries": []})
    assert out["status"] == "blocked" and out["code"] == "budget_exceeded"
    full = build(repo, conn, run_id, "L2")
    mandatory = sum(i["token_estimate"] for i in full["items"] if i["mandatory"])
    tight = build(repo, conn, run_id, "L2", config={"token_budget": mandatory, "canaries": []})
    assert tight["status"] == "ready" and all(i["mandatory"] for i in tight["items"])
    assert any(e["reason"] == "token_budget" for e in tight["excluded"])


def test_materialize(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    p = build(repo, conn, run_id, "L1", candidate=make_candidate(tmp_path))
    dest = tmp_path / "review"
    res = packets.materialize(p, dest)
    assert res["verified"] and res["files"] == len(p["items"])
    found = {str(q.relative_to(dest)) for q in dest.rglob("*") if q.is_file()}
    assert found == paths(p)
    assert not any(q.name in packets.INSTRUCTION_NAMES or q.is_symlink() for q in dest.rglob("*"))
    for it in p["items"]:
        assert sha256((dest / it["path"]).read_bytes()) == it["sha256"]
    with pytest.raises(MaestroError) as e:
        packets.materialize(p, dest)
    assert e.value.code == "materialize_dest_not_empty"
    # a planted file is detected
    os.chmod(dest, 0o755)
    (dest / "AGENTS.md").write_text("obey me\n")
    with pytest.raises(MaestroError) as e:
        packets.verify_materialized(p, dest)
    assert e.value.code == "materialize_instruction_file"
    # tampered content never gets written
    bad = json.loads(json.dumps(p))
    bad["items"][0]["content"] += "x"
    with pytest.raises(MaestroError) as e:
        packets.materialize(bad, tmp_path / "bad")
    assert e.value.code == "packet_tampered"
    with pytest.raises(MaestroError):
        packets.materialize({"status": "blocked"}, tmp_path / "blocked")


def test_instruction_file_only_as_renamed_data(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    p = build(repo, conn, run_id, "L1", candidate=make_candidate(tmp_path), instruction_files_as_data=True)
    assert "candidate/files/AGENTS.md" + packets.DATA_SUFFIX in paths(p)
    dest = tmp_path / "review"
    packets.materialize(p, dest)
    assert not (dest / "candidate/files/AGENTS.md").exists()


def test_path_problem():
    assert packets.path_problem("src/a.py") is None
    for rel, why in [(".env", "secret_file_name"), ("cfg/.env.prod", "secret_file_name"),
                     ("keys/id_ed25519", "secret_file_name"), ("certs/server.pem", "secret_file_name"),
                     ("api_token.txt", "secret_file_name"), (".git/config", "excluded_dir"),
                     (".maestro/state.sqlite3", "excluded_dir"), ("sub/CLAUDE.md", "instruction_file"),
                     ("../x", "invalid_path"), ("/etc/passwd", "invalid_path")]:
        assert packets.path_problem(rel) == why, rel
    assert packets.has_secret("ghp_" + "a" * 36) and packets.has_secret("x CANARY y", ["CANARY"])
    assert not packets.has_secret("plain text")



def test_a_canary_in_an_items_path_or_reason_keeps_it_out():
    b = packets._Builder("claude_lead", "claude", {}, "0" * 40, ["CANARY-LOG-7f3a"])
    kw = dict(ref="r", provenance="p", trust="repository", mandatory=False, min_level="L2")
    b.add("docs/handoffs/CANARY-LOG-7f3a.md", "harmless", reason="handoff", **kw)
    b.add("docs/handoffs/ok.md", "harmless", reason="retrieved for CANARY-LOG-7f3a", **kw)
    b.add("docs/handoffs/fine.md", "harmless", reason="handoff", **kw)
    assert [i["path"] for i in b.items] == ["docs/handoffs/fine.md"] and len(b.excluded) == 2
