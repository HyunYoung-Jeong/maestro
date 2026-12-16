"""Regressions for defects found in the P2 independent review (see docs/TEST_RESULTS.md)."""
import sqlite3
import subprocess
import sys

from maestro.artifacts import sha256
from test_flow import docs, run_dir, start, submit


def test_float_versions_are_rejected(repo):
    rid = start(repo)
    brief, plan = docs(repo, rid)
    for doc_brief, doc_plan in (({**brief, "brief_version": 1.0}, plan),
                                ({**brief, "schema_version": 2.0}, plan),
                                (brief, {**plan, "plan_version": 1.0})):
        out = submit(repo, rid, doc_brief, doc_plan)
        assert out["error"]["code"] in ("invalid_brief", "invalid_plan"), out
        assert "float" in out["error"]["message"]
    assert not (run_dir(repo, rid) / "brief-v1.0.json").exists()
    assert repo.flow("status", rid)["state"] == "draft"


def test_unrecorded_leftover_file_does_not_block_retry(repo):
    rid = start(repo)
    brief, plan = docs(repo, rid)
    # debris from an attempt that crashed after writing but before its DB commit
    (run_dir(repo, rid) / "plan-v1.json").write_text('{"stale": true}')
    out = submit(repo, rid, brief, plan)
    assert out["state"] == "specified", out
    frozen = (run_dir(repo, rid) / "plan-v1.json").read_bytes()
    assert repo.flow("status", rid)["artifacts"]["plan-v1.json"] == sha256(frozen)


def test_concurrent_attach_logs_one_event(repo, tmp_path):
    rid = repo.flow("new")["run_id"]
    req = tmp_path / "req.md"
    req.write_bytes(b"same request\n")
    code = "import sys; from maestro.cli import main; sys.exit(main(sys.argv[1:]))"
    procs = [subprocess.Popen([sys.executable, "-c", code, "attach-request", rid, "--file", str(req)],
                              cwd=repo.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
             for _ in range(8)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    db = sqlite3.connect(repo.root / ".maestro" / "state.sqlite3")
    n = db.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='request_attached'", (rid,)).fetchone()[0]
    assert n == 1
