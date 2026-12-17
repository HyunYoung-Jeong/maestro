"""Regression tests for the P4 independent-review defects (items 1-10). Workers run in-process
(spawn is replaced), and races are forced with hooks, never with sleeps."""

import subprocess
import sys

import pytest

from maestro import MaestroError, packets, reviews, store

from conftest import git
from test_review_loop import FINDING, V1, V2, implement, respond, setup_run


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(reviews, "spawn", lambda root, conn, run_id, job_id: calls.append(job_id) or 0)
    return calls


def conn_of(repo):
    return store.connect(repo.root / ".maestro")


def run_inline(repo, run_id, job_id):
    return reviews.run_job(repo.root, conn_of(repo), run_id, job_id)


def request(repo, conn, run_id):
    return reviews.request_review(repo.root, conn, run_id)


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


TWO_SLOTS = [{"slot_id": f"R-{i}", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
              "required": True, "phases": ["initial"]} for i in (1, 2)]
WIDE = {"max_review_rounds": 2, "max_review_calls": 4}


# 1 -------------------------------------------------------------------------------------------------
def test_checks_and_packet_use_the_frozen_candidate(repo, spawned, monkeypatch):
    tamper = [sys.executable, "-c", "import os; open(os.environ['TAMPER'], 'w').write('TAMPERED\\n')"]
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}}, check=tamper)
    st = implement(repo, conn, run_id)
    monkeypatch.setenv("TAMPER", str(repo.root / st["worktree"] / "src" / "resume.py"))
    out = request(repo, conn, run_id)
    assert out["state"] == "reviewing"
    pk = packets.load_packet(conn, repo.root, run_id, out["jobs"][0]["packet_id"])
    item = next(i for i in pk["items"] if i["path"] == "candidate/files/src/resume.py")
    assert item["content"] == V1                         # not the lead worktree's later bytes


def test_check_that_changes_the_tree_fails_validation(repo, spawned):
    dirty = [sys.executable, "-c", "open('junk.txt', 'w').write('x')"]
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}}, check=dirty)
    implement(repo, conn, run_id)
    out = request(repo, conn, run_id)
    assert out["state"] == "implementing" and out["job_id"] is None
    assert out["checks"][-1]["status"] == "failed" and out["checks"][-1]["reason"] == "tree_modified"
    assert not list((repo.root / ".maestro" / "runs" / run_id / "validations").glob("*/tree-*"))  # discarded


# 2 -------------------------------------------------------------------------------------------------
def test_multi_phase_required_slot_runs_its_phases(repo, spawned):
    """P7 replaces the R5' refusal: the initial phase starts now, reveal once every initial is stored."""
    blind = {"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "blind", "level": "L0",
             "required": True, "phases": ["initial", "reveal"]}
    indep = {**blind, "slot_id": "R-2", "mode": "independent", "level": "L1", "phases": ["initial"]}
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=[blind, indep],
                             budget={"max_review_rounds": 1, "max_review_calls": 3})
    implement(repo, conn, run_id)
    out = request(repo, conn, run_id)
    assert out["state"] == "reviewing" and {(j["review_slot_id"], j["phase"]) for j in out["jobs"]} == \
        {("R-1", "initial"), ("R-2", "initial")}
    for j in out["jobs"]:
        run_inline(repo, run_id, j["job_id"])
    phases = [(j["review_slot_id"], j["phase"]) for j in reviews.round_jobs(conn, run_id, 1)]
    assert ("R-1", "reveal") in phases and store.get_run(conn, run_id)["state"] == "reviewing"


def test_completion_needs_a_result_for_every_planned_slot(repo, spawned):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=TWO_SLOTS, budget=WIDE)
    implement(repo, conn, run_id)
    out = request(repo, conn, run_id)
    for j in out["jobs"]:
        run_inline(repo, run_id, j["job_id"])
    assert store.get_run(conn, run_id)["state"] == "responding"
    conn.execute("DELETE FROM review_jobs WHERE job_id=?", (out["jobs"][1]["job_id"],))  # a lost R-2 job
    assert respond(repo, run_id, out["jobs"][0], [])["state"] == "responding"


# 3 -------------------------------------------------------------------------------------------------
def test_concurrent_restart_restarts_once(repo, spawned, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"failure": "malformed_json"}})
    implement(repo, conn, run_id)
    job_id = request(repo, conn, run_id)["job_id"]
    run_inline(repo, run_id, job_id)
    spawned.clear()
    a, b = conn_of(repo), conn_of(repo)
    results, orig = [], reviews.round_jobs

    def hooked(c, *args, **kw):  # interleave B in any gap A leaves outside its transaction
        rows = orig(c, *args, **kw)
        if c is a and not c.in_transaction and not results:
            results.append(reviews.resume(repo.root, b, run_id, restart=True))
        return rows

    monkeypatch.setattr(reviews, "round_jobs", hooked)
    results.append(reviews.resume(repo.root, a, run_id, restart=True))
    results.append(reviews.resume(repo.root, b, run_id, restart=True))
    assert sum(len(r["resumed"]) for r in results) == 1 and spawned == [job_id]
    run_inline(repo, run_id, job_id)
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE role='codex_reviewer'").fetchone()[0] == 2


# 4 -------------------------------------------------------------------------------------------------
def test_crash_between_findings_write_and_commit(repo, spawned, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    job_id = request(repo, conn, run_id)["job_id"]
    orig = store.record_artifact

    def crash(c, rid, path, digest):
        if path.endswith("findings.json"):
            raise RuntimeError("crash after the file write")
        return orig(c, rid, path, digest)

    monkeypatch.setattr(store, "record_artifact", crash)
    with pytest.raises(RuntimeError):
        run_inline(repo, run_id, job_id)
    monkeypatch.setattr(store, "record_artifact", orig)
    conn.execute("UPDATE review_jobs SET pid=? WHERE job_id=?", (dead_pid(), job_id))  # the worker died
    assert reviews.resume(repo.root, conn, run_id, restart=True)["resumed"] == [job_id]
    assert run_inline(repo, run_id, job_id)["state"] == "done"
    j = reviews.job(conn, run_id, job_id)
    doc = reviews._frozen_json(conn, repo.root, run_id, j["result_ref"])
    last = conn.execute("SELECT attempt_id FROM invocations WHERE job_id=? ORDER BY id DESC", (job_id,)).fetchone()[0]
    assert doc["attempt_id"] == last
    assert conn.execute("SELECT COUNT(*) FROM artifacts WHERE path=?", (j["result_ref"],)).fetchone()[0] == 1


# 5 -------------------------------------------------------------------------------------------------
def test_stale_request_cannot_schedule_under_a_newer_plan(repo, spawned, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    orig, fired = packets.build_packet, []

    def hooked(*args, **kw):
        out = orig(*args, **kw)
        if not fired:  # a new plan is submitted and the run is back in validating meanwhile
            fired.append(1)
            brief = repo.json_file("brief-v2.json", run_id=run_id)
            plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2,
                                  routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
            assert repo.flow("submit", run_id, "--brief", repo.save("b.json", brief),
                             "--plan", repo.save("p.json", plan))["ok"]
            other = conn_of(repo)
            reviews.start_task(repo.root, other, run_id, "T-1")
            with store.tx(other):
                store.apply_transition(other, run_id, "candidates_submitted", {})
        return out

    monkeypatch.setattr(packets, "build_packet", hooked)
    with pytest.raises(MaestroError) as e:
        request(repo, conn, run_id)
    assert e.value.code == "version_conflict"
    assert conn.execute("SELECT COUNT(*) FROM review_jobs").fetchone()[0] == 0 and not spawned


# 6 -------------------------------------------------------------------------------------------------
def test_ready_only_while_implementing_and_latest_by_sequence(repo, spawned):
    run_id, conn = setup_run(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                    "claude_lead#2": {"write": {"src/resume.py": V2}}})
    a = implement(repo, conn, run_id)["commit"]
    ra = repo.flow("ready", run_id, "--task", "T-1")
    assert repo.flow("ready", run_id, "--task", "T-1")["candidate_id"] == ra["candidate_id"]
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    (wt / "src" / "resume.py").write_text(V2)               # a second commit before any review: by hand (no
    git(wt, "commit", "-qam", "v2")                          # headless lead call is owed until a finding)
    rb = repo.flow("ready", run_id, "--task", "T-1")
    git(wt, "reset", "-q", "--hard", a)
    assert repo.flow("ready", run_id, "--task", "T-1")["candidate_id"] == ra["candidate_id"]
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 2
    assert reviews.latest_candidate(conn, run_id, 1, "T-1")["candidate_id"] == ra["candidate_id"] != rb["candidate_id"]
    job_id = request(repo, conn, run_id)["job_id"]
    run_inline(repo, run_id, job_id)
    assert store.get_run(conn, run_id)["state"] == "responding"
    out = repo.flow("ready", run_id, "--task", "T-1")
    assert out["error"]["code"] == "invalid_state"


# 7 -------------------------------------------------------------------------------------------------
def test_reconcile_never_interrupts_a_replacement_worker(repo, spawned, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    job_id = request(repo, conn, run_id)["job_id"]
    conn.execute("UPDATE review_jobs SET state='running', pid=?, attempts=1 WHERE job_id=?", (dead_pid(), job_id))
    other = conn_of(repo)

    def alive(pid):  # while we look, a restart hands the job to a new worker
        other.execute("UPDATE review_jobs SET pid=?, attempts=2 WHERE job_id=?", (dead_pid() + 100000, job_id))
        return False

    monkeypatch.setattr(reviews, "_alive", alive)
    assert reviews.reconcile(conn, run_id) == []
    j = reviews.job(conn, run_id, job_id)
    assert j["state"] == "running" and j["attempts"] == 2
    assert store.get_run(conn, run_id)["state"] == "reviewing"


# 8 -------------------------------------------------------------------------------------------------
def test_concurrent_fake_reviewers_get_distinct_call_numbers(repo, spawned, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"findings": [FINDING]}, "codex_reviewer#2": {"findings": []}},
                             slots=TWO_SLOTS, budget=WIDE)
    implement(repo, conn, run_id)
    jobs = [j["job_id"] for j in request(repo, conn, run_id)["jobs"]]
    orig, fired = reviews._start_invocation, []

    def hooked(*args, **kw):
        if not fired:
            fired.append(1)
            run_inline(repo, run_id, jobs[1])
        return orig(*args, **kw)

    monkeypatch.setattr(reviews, "_start_invocation", hooked)
    run_inline(repo, run_id, jobs[0])
    counts = sorted(len(reviews._findings(conn, repo.root, reviews.job(conn, run_id, j))) for j in jobs)
    assert counts == [0, 1]


# 9 -------------------------------------------------------------------------------------------------
def test_no_checks_is_not_run_and_blocks_review(repo, spawned):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2, routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
    plan["integration"]["checks"] = []
    repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
              "--plan", repo.save("p.json", plan))
    implement(repo, conn, run_id)
    out = request(repo, conn, run_id)
    assert out["state"] == "implementing" and out["checks"][0]["status"] == "not_run" and not spawned


# 10 ------------------------------------------------------------------------------------------------
def test_retry_commit_success_resolves_needs_decision(repo, spawned):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    out = request(repo, conn, run_id)
    run_inline(repo, run_id, out["job_id"])
    respond(repo, run_id, out["jobs"][0], [{"finding_id": "F-01", "status": "needs_user"}])
    repo.write("docs/decisions/wip.md", "uncommitted\n")
    doc = {"decision": "d", "reason": "r", "evidence": "e"}
    pend = repo.flow("decide", run_id, "--scope", "project", "--branch", "main", "--file", repo.save("d.json", doc))
    assert pend["status"] == "decision_pending" and pend["state"] == "needs_decision"
    (repo.root / "docs" / "decisions" / "wip.md").unlink()
    done = repo.flow("decide", run_id, "--retry-commit")
    assert done["status"] == "committed" and done["state"] == "implementing"
    assert done["decision_id"] == pend["decision_id"]
