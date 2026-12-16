"""A/B review loop with fake adapters and real detached workers (no model calls)."""

import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from maestro import reviews, store

FINDING = {"id": "F-01", "criterion": "AC-1", "severity": "blocking", "location": "src/resume.py::resume",
           "condition": "resume after crash", "expected": "continue review", "observed": "reimplements",
           "evidence": "state falls through", "verify": "count implement calls"}
LEADS = {"claude_lead": ("claude", "codex"), "codex_lead": ("codex", "claude")}
V1 = "def resume():\n    return 'restart'\n"
V2 = "def resume():\n    return 'continue'\n"


def setup_run(repo, scenario, *, mode="claude_lead", wait=0.3, check=None, slots=None, budget=None,
              adapters="fake"):
    """Fake adapters (pinned at submit), one registered check, a submitted run. Returns (run_id, conn)."""
    lead, rev = LEADS[mode]
    cmd = check if check is not None else [sys.executable, "-c", "pass"]
    repo.write("orchestration/config.toml",
               "[checks.resume_same_job]\n" + (f"command = {json.dumps(cmd)}\n" if cmd else "") +
               f'\n[adapters]\nmode = "{adapters}"\nscenario = "orchestration/scenario.json"\n'
               f"\n[review]\nwait_seconds = {wait}\n")
    repo.write("orchestration/scenario.json", json.dumps(scenario))
    repo.commit("orchestration/config.toml", "orchestration/scenario.json", msg="fake config")
    run_id = repo.flow("new", "--topic", "resume")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"Resume the run after a crash.\n")
    brief = repo.json_file("brief-v2.json", run_id=run_id)
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, mode=mode)
    plan["tasks"][0].update(owner=lead, reviewer=rev)
    plan["integration"]["owner"] = lead
    plan["review_slots"] = slots or [{**plan["review_slots"][0], "reviewer": rev}]
    if budget:
        plan["budget"] = budget
    repo.flow("submit", run_id, "--brief", repo.save("brief.json", brief), "--plan", repo.save("plan.json", plan))
    return run_id, store.connect(repo.root / ".maestro")


def implement(repo, conn, run_id):
    return reviews.lead_implement(repo.root, conn, run_id, "T-1")


def review(repo, run_id):
    return repo.flow("review", run_id)


def wait_done(repo, run_id, job_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = repo.flow("review", run_id, "--wait", "--job", job_id)
        if out["state"] == "done":
            return out
    raise AssertionError("job did not finish")


def respond(repo, run_id, job, responses, **override):
    doc = {"job_id": job["job_id"], "scope_id": job["scope_id"], "candidate_id": job["candidate_id"],
           "responses": responses, **override}
    return repo.flow("respond", run_id, "--file", repo.save("resp.json", doc))


def calls(conn, run_id, role):
    return conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND role=?", (run_id, role)).fetchone()[0]


def njobs(conn, run_id):
    return conn.execute("SELECT COUNT(*) FROM review_jobs WHERE run_id=?", (run_id,)).fetchone()[0]


def state(conn, run_id):
    return store.get_run(conn, run_id)["state"]


@pytest.mark.parametrize("mode", ["claude_lead", "codex_lead"])
def test_round_trip_both_directions(repo, mode):
    lead, rev = LEADS[mode]
    run_id, conn = setup_run(repo, {f"{lead}_lead#1": {"write": {"src/resume.py": V1}},
                                    f"{lead}_lead#2": {"write": {"src/resume.py": V2}},
                                    f"{rev}_reviewer#1": {"findings": [FINDING]}}, mode=mode)
    implement(repo, conn, run_id)
    r1 = review(repo, run_id)
    assert r1["state"] == "reviewing" and r1["round"] == 1
    job = r1["jobs"][0]
    assert job["role"] == f"{rev}_reviewer" and job["reviewer"] == rev
    assert review(repo, run_id)["job_id"] == r1["job_id"]          # same request -> same job
    wait_done(repo, run_id, r1["job_id"])
    assert state(conn, run_id) == "responding"
    pk = json.loads((repo.root / ".maestro" / "runs" / run_id / "packets" / f"{job['packet_id']}.json").read_text())
    assert pk["destination"] == rev and pk["level"] == "L1"
    assert all(i["trust"] != "author_claim" for i in pk["items"])
    assert respond(repo, run_id, job, [{"finding_id": "F-01", "status": "fixed"}])["state"] == "implementing"
    implement(repo, conn, run_id)
    r2 = review(repo, run_id)
    assert r2["round"] == 2 and r2["candidate_id"] != r1["candidate_id"]
    wait_done(repo, run_id, r2["job_id"])
    assert respond(repo, run_id, r2["jobs"][0], [])["state"] == "done"
    assert calls(conn, run_id, f"{rev}_reviewer") == 2 and calls(conn, run_id, f"{lead}_lead") == 2


def test_stored_result_is_reused_without_new_calls(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    before = (calls(conn, run_id, "codex_reviewer"), njobs(conn, run_id))
    conn2 = store.connect(repo.root / ".maestro")  # "process restarted" before respond
    for _ in range(5):
        out = reviews.wait(repo.root, conn2, run_id, r["job_id"])
        assert out["state"] == "done" and out["result_ref"].endswith("findings.json")
    assert review(repo, run_id)["job_id"] == r["job_id"]
    assert (calls(conn2, run_id, "codex_reviewer"), njobs(conn2, run_id)) == before == (1, 1)
    assert state(conn2, run_id) == "responding"
    # the worker run again for a finished job does nothing
    assert repo.flow("_run-job", run_id, r["job_id"])["skipped"] is True
    assert calls(conn2, run_id, "codex_reviewer") == 1


def test_long_poll_counts_and_retry_after(repo):
    delay, wait = 1.5, 0.4
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"delay": delay, "findings": []}}, wait=wait)
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    t0, outs = time.monotonic(), []
    while True:
        assert time.monotonic() - t0 < 60, "review job never finished"
        out = repo.flow("review", run_id, "--wait", "--job", r["job_id"])
        outs.append(out)
        if out["state"] == "done":
            break
    duration = time.monotonic() - t0
    assert outs[0]["state"] == "running" and "elapsed" in outs[0]
    assert [o["retry_after"] for o in outs[:-1]][:3] == [0, 30, 60][:len(outs) - 1]
    assert len(outs) <= math.ceil(duration / wait) + 1
    assert conn.execute("SELECT poll_count FROM review_jobs").fetchone()[0] == len(outs)
    polled = conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='review_polled'", (run_id,)).fetchone()[0]
    assert polled == len(outs) and njobs(conn, run_id) == 1 and calls(conn, run_id, "codex_reviewer") == 1


def _running_pid(conn, job_id, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute("SELECT state, pid FROM review_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row["state"] == "running":
            inflight = conn.execute("SELECT COUNT(*) FROM invocations WHERE job_id=? AND ok IS NULL",
                                    (job_id,)).fetchone()[0]
            if inflight:
                return row["pid"]
        time.sleep(0.05)
    raise AssertionError("worker never started")


def test_killed_worker_is_interrupted_and_restart_reruns_only_that_job(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"delay": 120}, "codex_reviewer#2": {"findings": []}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    os.kill(_running_pid(conn, r["job_id"]), signal.SIGKILL)
    deadline = time.monotonic() + 10
    while repo.flow("status", run_id)["state"] != "interrupted":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    st = repo.flow("status", run_id)
    assert st["review_jobs"][0]["state"] == "interrupted" and "--restart" in st["next_command"]
    assert not repo.flow("reviews", run_id)["jobs"][0]["result_ref"]          # never "no findings"
    err = repo.flow("review", run_id, "--wait", "--job", r["job_id"])
    assert err["error"]["code"] == "review_job_interrupted"
    assert repo.flow("resume", run_id)["choices"] == ["--restart", "--check"]
    assert repo.flow("resume", run_id, "--check")["no_result"] == [r["job_id"]]
    out = repo.flow("resume", run_id, "--restart")
    assert out["resumed"] == [r["job_id"]] and out["state"] == "reviewing"
    wait_done(repo, run_id, r["job_id"])
    assert njobs(conn, run_id) == 1 and state(conn, run_id) == "responding"
    attempts = conn.execute("SELECT ok FROM invocations WHERE job_id=? ORDER BY id", (r["job_id"],)).fetchall()
    assert [a[0] for a in attempts] == [None, 1]   # killed attempt kept, one rerun
    assert calls(conn, run_id, "claude_lead") == 1  # implementation not repeated


@pytest.mark.parametrize("failure", ["malformed_json", "timeout", "schema_violation"])
def test_failed_reviewer_is_not_empty_findings(repo, failure):
    step = {"delay": 999} if failure == "timeout" else {"failure": failure}
    if failure == "schema_violation":
        step = {"findings": [FINDING, FINDING]}  # duplicate ids
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}, "codex_reviewer#1": step})
    if failure == "timeout":
        cfg = repo.root / "orchestration" / "config.toml"
        cfg.write_text(cfg.read_text() + "timeout_seconds = 5\n")
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    deadline = time.monotonic() + 30
    while True:
        out = repo.flow("review", run_id, "--wait", "--job", r["job_id"])
        if not out["ok"]:
            break
        assert time.monotonic() < deadline
    assert out["error"]["code"] == "review_job_failed" and out["error"]["failure"] == failure
    assert state(conn, run_id) == "reviewing"
    assert not list((repo.root / ".maestro" / "runs" / run_id).rglob("findings.json"))
    err = respond(repo, run_id, r["jobs"][0], [])
    assert err["error"]["code"] == "results_not_ready"
    assert repo.flow("status", run_id)["next_command"].endswith("--restart")
    repo.flow("resume", run_id, "--restart")       # call #2 has no step: findings []
    wait_done(repo, run_id, r["job_id"])
    assert state(conn, run_id) == "responding"


def test_respond_guards(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"delay": 1.0, "findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    job = r["jobs"][0]
    assert respond(repo, run_id, job, [])["error"]["code"] == "results_not_ready"
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, job, [], candidate_id="0" * 64)["error"]["code"] == "response_mismatch"
    assert respond(repo, run_id, job, [])["error"]["code"] == "missing_responses"
    assert respond(repo, run_id, job, [{"finding_id": "F-09", "status": "fixed"}])["error"]["code"] == "invalid_response"
    assert respond(repo, run_id, job, [{"finding_id": "F-01", "status": "ok"}])["error"]["code"] == "invalid_response"
    assert state(conn, run_id) == "responding"
    out = respond(repo, run_id, job, [{"finding_id": "F-01", "status": "disputed", "evidence": "test x"}])
    assert out["state"] == "implementing"                 # blocking finding open: never done
    again = respond(repo, run_id, job, [{"finding_id": "F-01", "status": "disputed", "evidence": "test x"}])
    assert again["idempotent"] is True
    other = respond(repo, run_id, job, [{"finding_id": "F-01", "status": "fixed"}])
    assert other["error"]["code"] == "response_conflict"
    # a dispute re-reviews the same candidate in a new round
    r2 = review(repo, run_id)
    assert r2["round"] == 2 and r2["candidate_id"] == r["candidate_id"] and r2["job_id"] != r["job_id"]


def test_done_needs_every_required_response(repo):
    slots = [{"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
              "required": True, "phases": ["initial"]},
             {"slot_id": "R-2", "scope_id": "T-1", "reviewer": "codex", "mode": "context_aware", "level": "L2",
              "required": True, "phases": ["initial"]}]
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=slots,
                             budget={"max_review_rounds": 2, "max_review_calls": 4})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    assert len(r["jobs"]) == 2
    for j in r["jobs"]:
        wait_done(repo, run_id, j["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"   # R-2 response missing
    assert respond(repo, run_id, r["jobs"][1], [])["state"] == "done"


def test_old_plan_response_is_history_only(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    brief = repo.json_file("brief-v2.json", run_id=run_id)
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2, routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
    assert repo.flow("submit", run_id, "--brief", repo.save("brief.json", brief),
                     "--plan", repo.save("plan.json", plan))["state"] == "specified"
    out = respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])
    assert out["stale"] is True and out["state"] == "specified"
    assert conn.execute("SELECT stale FROM responses").fetchone()[0] == 1


def test_budget_exhausted_needs_decision_then_extension(repo):
    run_id, conn = setup_run(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                    "claude_lead#2": {"write": {"src/resume.py": V2}},
                                    "codex_reviewer#1": {"findings": [FINDING]}},
                             budget={"max_review_rounds": 1, "max_review_calls": 1})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    out = respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])
    assert out["state"] == "needs_decision" and "decide" in out["next_command"]
    assert repo.flow("status", run_id)["next_command"].startswith("./dev/flow decide")
    d = repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "one more round",
                                                                    "extra_review_rounds": 1}))
    assert d["state"] == "implementing"
    implement(repo, conn, run_id)
    r2 = review(repo, run_id)
    assert r2["round"] == 2
    wait_done(repo, run_id, r2["job_id"])
    assert respond(repo, run_id, r2["jobs"][0], [])["state"] == "done"


def test_budget_exhausted_at_request(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}},
                             budget={"max_review_rounds": 1, "max_review_calls": 1})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "needs_user"}])
    assert state(conn, run_id) == "needs_decision"
    before = njobs(conn, run_id)
    for _ in range(3):
        repo.flow("review", run_id, "--wait", "--job", r["job_id"])
    assert njobs(conn, run_id) == before   # polling never creates jobs or rounds


def test_leftover_changes_return_paths_and_no_job(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    st = implement(repo, conn, run_id)
    wt = st["worktree"]
    (repo.root / wt / "src" / "extra.py").write_text("x = 1\n")
    (repo.root / wt / "docs").mkdir()
    (repo.root / wt / "docs" / "out.md").write_text("out of scope\n")
    out = review(repo, run_id)
    assert out["error"]["code"] == "candidate_not_ready"
    assert {u["path"] for u in out["error"]["uncommitted"]} == {"src/extra.py", "docs/out.md"}
    assert {v["path"] for v in out["error"]["violations"]} == {"docs/out.md"}
    assert njobs(conn, run_id) == 0 and state(conn, run_id) == "implementing"


@pytest.mark.parametrize("check,status", [([sys.executable, "-c", "raise SystemExit(3)"], "failed"),
                                          ([], "not_run")])
def test_checks_gate_review(repo, check, status):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}}, check=check)
    implement(repo, conn, run_id)
    out = review(repo, run_id)
    assert out["state"] == "implementing" and out["job_id"] is None
    assert out["checks"][0]["status"] == status
    assert (out["checks"][0].get("exit_code") == 3) == (status == "failed")
    assert njobs(conn, run_id) == 0 and state(conn, run_id) == "implementing"


def manual_lead(repo, conn, run_id, files):
    """A human/interactive lead: `flow context`, edit, commit (no adapter call)."""
    wt = Path(reviews.start_task(repo.root, conn, run_id, "T-1")["worktree"])
    for rel, text in files.items():
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(text)
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "lead"],
                   check=True)
    return wt


def test_real_mode_refuses_unconfigured_roles(repo):
    run_id, conn = setup_run(repo, {}, mode="codex_lead", adapters="real")
    manual_lead(repo, conn, run_id, {"src/resume.py": V1})
    out = review(repo, run_id)
    assert out["error"]["code"] == "role_unconfigured" and out["error"]["roles"] == ["claude_reviewer"]
    assert state(conn, run_id) == "implementing" and njobs(conn, run_id) == 0
