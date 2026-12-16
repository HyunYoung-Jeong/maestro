"""P7 mode C (parallel) and delegations, fake adapters only. Review workers run in-process
(spawn is replaced); races are forced with hooks, never with sleeps."""

import json
import sys

import pytest

from maestro import MaestroError, integration, packets, reviews, store

from conftest import git
from test_review_loop import FINDING

A1, A2 = "def a():\n    return 1\n", "def a():\n    return 2\n"
B1, B2 = "def b():\n    return 1\n", "def b():\n    return 2\n"
PASS = [sys.executable, "-c", "pass"]
SLOTS = [{"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
          "required": True, "phases": ["initial"]},
         {"slot_id": "R-2", "scope_id": "T-2", "reviewer": "claude", "mode": "independent", "level": "L1",
          "required": True, "phases": ["initial"]}]


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(reviews, "spawn", lambda root, conn, run_id, job_id: calls.append(job_id) or 0)
    return calls


def setup_c(repo, scenario, *, check=PASS, glue=(), a_paths=("src/a/",), b_paths=("src/b/",), slots=None,
            budget=None):
    """A submitted mode C run: T-1 (claude) owns src/a/, T-2 (codex) owns src/b/, Claude integrates."""
    repo.write("orchestration/config.toml",
               "[checks.resume_same_job]\n" + (f"command = {json.dumps(check)}\n" if check else "") +
               '\n[adapters]\nmode = "fake"\nscenario = "orchestration/scenario.json"\n\n[review]\nwait_seconds = 0.3\n')
    repo.write("orchestration/scenario.json", json.dumps(scenario))
    repo.commit("orchestration/config.toml", "orchestration/scenario.json", msg="fake config")
    run_id = repo.flow("new", "--topic", "parallel")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"Split the resume work in two.\n")
    brief = repo.json_file("brief-v2.json", run_id=run_id)
    plan = repo.json_file("plan-v3-parallel.json", run_id=run_id, contract_refs=[], review_slots=slots or SLOTS,
                          budget=budget or {"max_review_rounds": 2, "max_review_calls": 4})
    plan["tasks"][0]["owned_paths"], plan["tasks"][1]["owned_paths"] = list(a_paths), list(b_paths)
    plan["integration"] = {"owner": "claude", "owned_paths": list(glue), "checks": ["resume_same_job"]}
    out = repo.flow("submit", run_id, "--brief", repo.save("brief.json", brief), "--plan", repo.save("plan.json", plan))
    assert out["ok"], out
    return run_id, store.connect(repo.root / ".maestro")


def conn_of(repo):
    return store.connect(repo.root / ".maestro")


def wt(repo, run_id, task):
    return repo.root / ".maestro" / "worktrees" / run_id / task


def implement(repo, conn, run_id, *tasks):
    for t in tasks:
        reviews.lead_implement(repo.root, conn, run_id, t)


def ready(repo, conn, run_id, task):
    return integration.ready(repo.root, conn, run_id, task)


def drive(repo, run_id):
    """Run every queued review job in-process until none is left (later phases included)."""
    c = conn_of(repo)
    for _ in range(50):  # bounded: every phase of a round is a few batches at most
        queued = [r["job_id"] for r in c.execute("SELECT job_id FROM review_jobs WHERE run_id=? AND state='queued'"
                                                 " ORDER BY created_ts, review_slot_id", (run_id,))]
        if not queued:
            return
        for job_id in queued:
            reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    raise AssertionError("drive: review jobs kept appearing")


def respond(repo, conn, run_id, job, statuses=None):
    findings = reviews._findings(conn, repo.root, job)
    doc = {"job_id": job["job_id"], "scope_id": job["scope_id"], "candidate_id": job["candidate_id"],
           "responses": [{"finding_id": f["id"], "status": (statuses or "fixed")} for f in findings]}
    return reviews.respond(repo.root, conn, run_id, doc)


def record_of(repo, conn, run_id, integ):
    run = store.get_run(conn, run_id)
    return integration._record(conn, repo.root, run, integ,
                               integration.checks_sha(repo.root, reviews.plan_of(conn, repo.root, run)))


def state(conn, run_id):
    return store.get_run(conn, run_id)["state"]


def calls(conn, run_id, role, method="review"):
    return conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND role=? AND method=?",
                        (run_id, role, method)).fetchone()[0]


def packet_paths(conn, repo, run_id, job):
    return {i["path"] for i in packets.load_packet(conn, repo.root, run_id, job["packet_id"])["items"]}


def commit_in(path, rel, text, msg="edit"):
    (path / rel).parent.mkdir(parents=True, exist_ok=True)
    (path / rel).write_text(text)
    git(path, "add", "--", rel)
    git(path, "commit", "-q", "-m", msg)


# --- §7 "병렬 후보와 통합" + "양방향 검토" ------------------------------------------------------

def test_parallel_candidates_integrate_cross_review_and_finish_on_one_sha(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/x.py": A1}},
                                  "claude_lead#2": {"write": {"src/a/x.py": A2}},
                                  "codex_lead#1": {"write": {"src/b/y.py": B1}},
                                  "codex_lead#2": {"write": {"src/b/y.py": B2}},
                                  "codex_reviewer#1": {"findings": [FINDING]},
                                  "claude_reviewer#1": {"findings": [FINDING]}})
    assert reviews.next_command(conn, run_id).endswith("--task TASK")
    implement(repo, conn, run_id, "T-1", "T-2")
    assert reviews.next_command(conn, run_id) == f"./dev/flow ready {run_id} --task T-1"
    r1, r2 = ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    assert r1["candidate_sha"] != r2["candidate_sha"] and r1["status"] == r2["status"] == "ready"
    assert reviews.next_command(conn, run_id) == f"./dev/flow review {run_id}"
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing" and out["round"] == 1
    jobs = {j["scope_id"]: j for j in out["jobs"]}
    assert (jobs["T-1"]["reviewer"], jobs["T-2"]["reviewer"]) == ("codex", "claude")   # each reviews the other
    assert {p for p in packet_paths(conn, repo, run_id, jobs["T-1"]) if p.startswith("candidate/files")} == \
        {"candidate/files/src/a/x.py"}                                                  # its scope of the result
    rec = record_of(repo, conn, run_id, out)
    assert rec["inputs"] == {"T-1": {"candidate_id": r1["candidate_id"], "candidate_sha": r1["candidate_sha"]},
                             "T-2": {"candidate_id": r2["candidate_id"], "candidate_sha": r2["candidate_sha"]}}
    assert rec["coverage"]["src/a/x.py"] == {"scope": "T-1", "author": "claude", "reviewers": ["codex"]}
    drive(repo, run_id)
    assert state(conn, run_id) == "responding"
    done = reviews.round_jobs(conn, run_id, 1)
    # the same F-01 from both sides stays linked to its own job and scope
    assert sorted((j["scope_id"], f["id"]) for j in done for f in reviews._findings(conn, repo.root, j)) == \
        [("T-1", "F-01"), ("T-2", "F-01")]
    assert respond(repo, conn, run_id, done[0])["state"] == "responding"                 # one response missing
    assert respond(repo, conn, run_id, done[1])["state"] == "implementing"
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    out2 = reviews.request_review(repo.root, conn, run_id)
    assert out2["round"] == 2 and out2["candidate_id"] != out["candidate_id"]
    drive(repo, run_id)
    for j in reviews.round_jobs(conn, run_id, 1):
        last = respond(repo, conn, run_id, j)
    assert last["state"] == "done"
    final = reviews.latest_candidate(conn, run_id, 1, "integration")
    assert {j["candidate_id"] for j in reviews.round_jobs(conn, run_id, 1)} == {final["candidate_id"]}
    run = store.get_run(conn, run_id)
    assert integration.current_problems(repo.root, conn, run, reviews.plan_of(conn, repo.root, run), final) == []


def test_individual_checks_pass_but_the_integration_check_fails(repo, spawned):
    both = [sys.executable, "-c", "import os, sys; sys.exit(os.path.exists('src/a/x.py') and os.path.exists('src/b/y.py'))"]
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}}}, check=both)
    implement(repo, conn, run_id, "T-1", "T-2")
    assert ready(repo, conn, run_id, "T-1")["status"] == ready(repo, conn, run_id, "T-2")["status"] == "ready"
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "implementing" and out["job_id"] is None and out["reason"] == "checks_not_passed"
    assert not spawned and state(conn, run_id) == "implementing"


def test_integrator_additions_need_the_counterpart_review_and_never_overwrite(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}}}, glue=["tests/integration/"])
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    first = reviews.request_review(repo.root, conn, run_id)
    assert first["integration_prepared"] and first["merged"] == ["T-1", "T-2"] and not spawned
    iwt = wt(repo, run_id, "integration")
    (iwt / "src" / "b" / "y.py").write_text("hijacked\n")                       # another team's file
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "integration_scope_violation" and e.value.details["paths"] == ["src/b/y.py"]
    git(iwt, "checkout", "--", "src/b/y.py")
    commit_in(iwt, "src/b/y.py", "hijacked\n")                                  # committed by hand
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "integration_mismatch"
    assert any(p["path"] == "src/b/y.py" and p["task_id"] == "T-2" for p in e.value.details["problems"])
    git(iwt, "reset", "-q", "--hard", "HEAD~1")
    (iwt / "tests" / "integration").mkdir(parents=True)
    (iwt / "tests" / "integration" / "test_glue.py").write_text("def test_glue():\n    pass\n")
    out = reviews.request_review(repo.root, conn, run_id)                        # runtime commits the glue
    assert out["state"] == "reviewing"
    jobs = {j["scope_id"]: j for j in out["jobs"]}
    assert "candidate/files/tests/integration/test_glue.py" in packet_paths(conn, repo, run_id, jobs["T-1"])
    assert "candidate/files/tests/integration/test_glue.py" not in packet_paths(conn, repo, run_id, jobs["T-2"])
    rec = record_of(repo, conn, run_id, out)
    assert rec["coverage"]["tests/integration/test_glue.py"] == {"scope": "T-1", "author": "claude",
                                                                "reviewers": ["codex"], "integrator_addition": True}


# --- flow ready ---------------------------------------------------------------------------------

def test_ready_returns_out_of_scope_new_and_uncommitted_changes(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    t1 = wt(repo, run_id, "T-1")
    (t1 / "src" / "a" / "new.py").write_text("x = 1\n")                         # new, not committed
    (t1 / "src" / "a" / "x.py").write_text(A2)                                  # modified, not committed
    commit_in(t1, "src/b/sneaky.py", "y = 1\n")                                 # out of scope, committed
    out = repo.flow("ready", run_id, "--task", "T-1")["error"]
    assert out["code"] == "candidate_not_ready"
    assert [v["path"] for v in out["violations"]] == ["src/b/sneaky.py"]
    assert {(c["path"], c["source"]) for c in out["uncommitted"]} == {("src/a/new.py", "untracked"),
                                                                      ("src/a/x.py", "unstaged")}
    assert conn.execute("SELECT COUNT(*) FROM ready_records").fetchone()[0] == 0


def test_missing_evidence_is_recorded_and_retry_reuses_the_record(repo, spawned):
    run_id, conn = setup_c(repo, {"codex_lead": {"write": {"src/b/y.py": B1}}}, check=None)   # no command
    implement(repo, conn, run_id, "T-2")
    for _ in range(2):
        with pytest.raises(MaestroError) as e:
            ready(repo, conn, run_id, "T-2")
        assert e.value.code == "missing_evidence" and e.value.details["missing_evidence"][0]["status"] == "not_run"
    assert e.value.details["reused"] is True
    assert conn.execute("SELECT COUNT(*) FROM ready_records").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM validations").fetchone()[0] == 1           # checks ran once


def test_ready_retry_with_the_same_input_reuses_the_record(repo, spawned):
    run_id, conn = setup_c(repo, {"codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-2")
    a, b = ready(repo, conn, run_id, "T-2"), ready(repo, conn, run_id, "T-2")
    assert (a["reused"], b["reused"]) == (False, True) and a["candidate_id"] == b["candidate_id"]
    assert conn.execute("SELECT COUNT(*) FROM validations").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type='task_ready'").fetchone()[0] == 1


def test_concurrent_ready_calls_keep_one_record(repo, spawned, monkeypatch):
    run_id, conn = setup_c(repo, {"codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-2")
    other, results, orig, fired = conn_of(repo), [], reviews._run_checks, []

    def hooked(*a, **kw):  # B runs its whole ready while A is between freezing and recording
        if not fired:
            fired.append(1)
            results.append(ready(repo, other, run_id, "T-2"))
        return orig(*a, **kw)

    monkeypatch.setattr(reviews, "_run_checks", hooked)
    mine = ready(repo, conn, run_id, "T-2")
    assert mine["candidate_id"] == results[0]["candidate_id"] and {mine["reused"], results[0]["reused"]} == {True, False}
    assert conn.execute("SELECT COUNT(*) FROM ready_records").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type='task_ready'").fetchone()[0] == 1


def test_a_ready_record_goes_stale_when_the_task_changes(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    commit_in(wt(repo, run_id, "T-1"), "src/a/later.py", "z = 1\n")               # after ready
    (wt(repo, run_id, "T-2") / "src" / "b" / "y.py").write_text(B2)              # uncommitted after ready
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "tasks_not_ready"
    assert {t["task_id"]: t["reason"] for t in e.value.details["tasks"]} == {"T-1": "stale_ready", "T-2": "stale_ready"}
    assert e.value.details["tasks"][1]["uncommitted"] == ["src/b/y.py"] and not spawned


def test_an_unready_task_blocks_integration(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    ready(repo, conn, run_id, "T-1")
    out = repo.flow("review", run_id)["error"]
    assert out["code"] == "tasks_not_ready" and out["tasks"] == [{"task_id": "T-2", "reason": "not_ready"}]
    assert out["next_command"] == f"./dev/flow ready {run_id} --task T-2"


def test_an_integration_conflict_goes_back_to_the_owners(repo, spawned, monkeypatch):
    # plan validation now refuses pkg/a vs pkg/a/b.py; force it through to cover the merge-conflict guard
    from maestro import spec
    monkeypatch.setattr(spec, "_overlap", lambda a, b: a.rstrip("/") == b.rstrip("/"))
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"pkg/a": "file\n"}},
                                  "codex_lead": {"write": {"pkg/a/b.py": "dir\n"}}},
                           a_paths=("pkg/a",), b_paths=("pkg/a/b.py",))
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "integration_conflict" and e.value.details["task_id"] == "T-2"
    assert set(e.value.details["owners"].values()) <= {"T-1", "T-2"}
    assert integration.workspace.uncommitted(wt(repo, run_id, "integration")) == []      # merge aborted
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type='integration_conflict'").fetchone()[0] == 1
    assert state(conn, run_id) == "implementing" and not spawned


# --- §7 "예산·경쟁 상태" ------------------------------------------------------------------------

def test_both_reviews_are_one_round_and_a_restart_reuses_the_stored_result(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}},
                                  "claude_reviewer#1": {"failure": "timeout"}})
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["round"] == 1 and len(out["jobs"]) == 2 and len(spawned) == 2
    drive(repo, run_id)                                                          # R-1 done, R-2 failed
    by = {j["scope_id"]: j for j in reviews.round_jobs(conn, run_id, 1)}
    assert (by["T-1"]["state"], by["T-2"]["state"]) == ("done", "failed")
    for _ in range(3):                                                           # polls and reconnects
        assert reviews.wait(repo.root, conn_of(repo), run_id, by["T-1"]["job_id"], seconds=0)["state"] == "done"
    assert reviews.request_review(repo.root, conn, run_id)["existing"] is True   # no new job or round
    reviews.resume(repo.root, conn, run_id, restart=True)
    drive(repo, run_id)
    assert state(conn, run_id) == "responding"
    assert (calls(conn, run_id, "codex_reviewer"), calls(conn, run_id, "claude_reviewer")) == (1, 2)
    assert conn.execute("SELECT COUNT(*), MAX(round) FROM review_jobs").fetchone()[:] == (2, 1)


# --- §7 "양쪽 Slack 재개" (question box, per task) --------------------------------------------

def test_one_lead_waits_on_a_question_while_the_other_proceeds(repo, spawned):
    human = {"route": "human", "options": [{"id": "A", "label": "keep"}, {"id": "B", "label": "change"}]}
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}},
                                  "chief_orchestrator": {"classification": human}})
    implement(repo, conn, run_id, "T-1", "T-2")
    q = repo.flow("ask", run_id, "--file", repo.save("q.json", {
        "asker": "codex_lead", "issue": "storage format", "text": "Which format?", "task_id": "T-2",
        "blocked_tasks": [{"task_id": "T-2", "resume_point": "implementing"}]}))
    assert q["run_state"] == "implementing"                                     # Claude's T-1 is still runnable
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"
    out = repo.flow("decide", run_id, "--question", q["question_id"], "--file", repo.save("a.json", {"choice": "A"}))
    assert [r["task_id"] for r in out["resumed"]] == ["T-2"]
    again = repo.flow("decide", run_id, "--question", q["question_id"], "--file", repo.save("a.json", {"choice": "A"}))
    assert again["resumed"] == [] and conn.execute(
        "SELECT COUNT(*) FROM events WHERE type='task_resumed'").fetchone()[0] == 1


# --- §7 "배정 검증" for mode C ------------------------------------------------------------------

@pytest.mark.parametrize("change, message", [
    (lambda p: p["integration"].update(owner=["claude", "codex"]), "schema violation"),       # two integrators
    (lambda p: p["review_slots"][0].update(reviewer="claude"), "reviewer must differ"),         # self review
    (lambda p: p["tasks"][1].update(owned_paths=["src/session/x.py"]), "overlap"),             # duplicate path
    (lambda p: [t.update(criteria=[]) for t in p["tasks"]], "schema violation"),               # no criteria
    (lambda p: p["tasks"][1].update(owner="claude"), "one main task per lead"),
])
def test_parallel_assignment_is_validated(repo, change, message):
    run_id = repo.flow("new", "--topic", "parallel")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    plan = repo.json_file("plan-v3-parallel.json", run_id=run_id)
    change(plan)
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p.json", plan))["error"]
    assert out["code"] == "invalid_plan" and message in out["message"]


def test_status_shows_each_task_and_the_integration(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1")
    par = repo.flow("status", run_id)["parallel"]
    assert [(t["task_id"], t["ready"]) for t in par["tasks"]] == [("T-1", "ready"), ("T-2", None)]
    assert par["integration"] is None and par["integration_owner"] == "claude"


# --- delegations (§4.2, §7 "worker 범위 검사") --------------------------------------------------

def delegation(task_id, parent, paths, lead="claude", criteria=("AC-1",)):
    return {"task_id": task_id, "parent_task_id": parent, "lead": lead, "role": "worker", "model": "sonnet",
            "reason": "separate the tests", "inputs": ["src/a/x.py"], "owned_paths": list(paths),
            "allowed_actions": ["edit", "run tests"], "expected_output": "tests", "criteria": list(criteria)}


def test_a_child_never_owns_more_than_its_parent(repo, spawned):
    run_id, conn = setup_c(repo, {})
    reviews.start_task(repo.root, conn, run_id, "T-1")
    ok = integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    assert ok["worker_base_sha"] and ok["workspace"] and ok["parent_run_id"] == run_id
    assert integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))["idempotent"]
    nested = integration.delegate(repo.root, conn, run_id, delegation("W-2", "W-1", ["src/a/tests/unit/"]))
    assert nested["parent_task_id"] == "W-1"
    read_only = integration.delegate(repo.root, conn, run_id, delegation("W-5", "T-1", []))
    assert read_only["workspace"] is None
    for bad in (delegation("W-3", "T-1", ["src/"]),                 # wider than the parent
                delegation("W-3", "W-1", ["src/a/"]),               # wider than its parent delegation
                delegation("W-3", "T-1", ["src/b/"]),               # the other task's scope
                delegation("W-3", "T-1", ["src/a/t/"], lead="codex"),
                delegation("W-3", "T-1", ["src/a/t/"], criteria=("AC-9",)),
                {**delegation("W-3", "T-1", ["src/a/t/"]), "extra": 1}):
        with pytest.raises(MaestroError) as e:
            integration.delegate(repo.root, conn, run_id, bad)
        assert e.value.code == "invalid_delegation"
    with pytest.raises(MaestroError) as e:
        integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/other/"]))
    assert e.value.code == "delegation_conflict"


def test_worker_scope_check_holds_only_that_worker_and_blocks_its_merge(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    integration.delegate(repo.root, conn, run_id, delegation("W-2", "T-1", ["src/a/tests/"]))
    w1, w2 = wt(repo, run_id, "W-1"), wt(repo, run_id, "W-2")
    commit_in(w1, "src/a/tests/test_x.py", "def test_x():\n    pass\n")
    commit_in(w2, "src/a/x.py", "rewritten\n")                                   # outside W-2's scope
    (w2 / "src" / "a" / "tests").mkdir(parents=True, exist_ok=True)
    (w2 / "src" / "a" / "tests" / "extra.py").write_text("x\n")                   # left uncommitted
    c1, c2 = (integration.worker_check(repo.root, conn, run_id, w) for w in ("W-1", "W-2"))
    assert c1["ok"] and not c1["held"]                                           # not charged for W-2
    assert c2["held"] and [v["path"] for v in c2["violations"]] == ["src/a/x.py"]
    assert [u["path"] for u in c2["uncommitted"]] == ["src/a/tests/extra.py"]
    t1 = wt(repo, run_id, "T-1")
    git(t1, "merge", "-q", "--no-edit", f"maestro/{run_id}/W-1")                 # the checked worker: fine
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"
    git(t1, "merge", "-q", "--no-edit", "-X", "theirs", f"maestro/{run_id}/W-2")  # the held one
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held" and e.value.details["delegations"][0]["task_id"] == "W-2"


def test_demo_parallel_runs_mode_c_end_to_end(tmp_path, capsys):
    from maestro.cli import main
    assert main(["demo", "--fake", "--execution", "parallel", "--dir", str(tmp_path / "d")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["final_state"] == "done" and out["reviewed_sha_equals_final"]
    assert [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []]
    assert out["rounds"][1]["ready_reused"] == {"T-1": False, "T-2": True}      # T-2's passing work reused
    assert out["invocations"]["codex_lead.implement"] == 1
    assert main(["demo", "--real", "--execution", "parallel", "--dir", str(tmp_path / "e")]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_supported"


@pytest.mark.parametrize("a,b,hit", [("pkg/a", "pkg/a/b.py", True), ("pkg/a/", "pkg/a/b.py", True),
                                     ("tests/", "tests_old/x", False), ("src/x.py", "src/x.py", True),
                                     ("pkg/ab", "pkg/a/b", False)])
def test_owned_paths_overlap_by_path_component(a, b, hit):
    from maestro import spec
    assert spec._overlap(a, b) is hit and spec._overlap(b, a) is hit
