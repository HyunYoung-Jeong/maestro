"""P1-3 / ADR-0019: plan.specialist_jobs validated at submit and driven by due_jobs/run_plan_job through
the existing specialists machinery (fake adapters only)."""

import copy
import json

import pytest

from maestro import MaestroError, specialists, store
from maestro.spec import validate_plan

from test_p8_specialists import ADVICE, claim, doc_out, invocations, play, sha, submit
from test_review_loop import FINDING, V1, V2, implement, respond, review, setup_run, state, wait_done

DOC_REF = "task:T-1:src/resume.py"


def job(job_id, kind, **kw):
    return {"job_id": job_id, "kind": kind, "purpose": f"{kind} job", "depends_on": [], "inputs": [],
            "when": "after_review", "required": False, "budget": 3, **kw}


def plan_run(repo, monkeypatch, scenario, jobs):
    orig = repo.json_file
    monkeypatch.setattr(repo, "json_file", lambda name, **kw: {
        **orig(name, **kw), **({"specialist_jobs": jobs} if name.startswith("plan") else {})})
    return setup_run(repo, scenario)


def to_review(repo, conn, run_id):
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    return r


def due(repo, conn, run_id, stage):
    return specialists.due_jobs(repo.root, conn, run_id, stage)


def run_job(repo, conn, run_id, job_id):
    return specialists.run_plan_job(repo.root, conn, run_id, job_id)


# --- validation at submit ------------------------------------------------------------------------------

def _plan(jobs):
    plan = json.loads((__import__("conftest").FIXTURES / "plan-v3-claude-lead.json").read_text())
    brief = json.loads((__import__("conftest").FIXTURES / "brief-v2.json").read_text())
    plan["specialist_jobs"] = jobs
    return plan, brief


GOOD = [job("S-1", "advice", inputs=["brief"], when="before_implementation", required=True, budget=1),
        job("S-2", "document", depends_on=["S-1", "T-1"], inputs=["brief", "task:T-1", DOC_REF], required=True,
            reviewers=["codex", "claude"], output="docs/summary_ko.md", budget=9),
        job("S-3", "ops_report", depends_on=["T-1"], when="after_tasks", budget=1)]

BAD = {
    "cycle": [job("S-1", "advice", depends_on=["S-2"]), job("S-2", "advice", depends_on=["S-1"])],
    "self": [job("S-1", "advice", depends_on=["S-1"])],
    "unknown_dep": [job("S-1", "advice", depends_on=["S-9"])],
    "unknown_task": [job("S-1", "advice", depends_on=["T-7"])],
    "unknown_kind": [job("S-1", "poem")],
    "dup": [job("S-1", "advice"), job("S-1", "advice")],
    "task_input_without_dep": [job("S-1", "advice", inputs=["task:T-1"])],
    "bad_input": [job("S-1", "advice", inputs=["file:/etc/passwd"])],
    "task_before_impl": [job("S-1", "advice", depends_on=["T-1"], when="before_implementation")],
    "later_dep": [job("S-1", "advice", when="after_tasks", depends_on=["S-2"]), job("S-2", "advice")],
    "one_reviewer": [job("S-1", "document", inputs=["brief"], reviewers=["claude"])],
    "doc_no_inputs": [job("S-1", "document")],
    "doc_budget": [job("S-1", "document", inputs=["brief"], budget=2)],
    "advice_reviewers": [job("S-1", "advice", reviewers=["claude"])],
    "missing_budget": [{k: v for k, v in job("S-1", "advice").items() if k != "budget"}],
}


def test_a_plan_with_specialist_jobs_validates_and_empty_stays_valid():
    for jobs in (GOOD, []):
        plan, brief = _plan(copy.deepcopy(jobs))
        assert validate_plan(plan, brief, {"resume_same_job"})["specialist_jobs"] == jobs


@pytest.mark.parametrize("name", sorted(BAD))
def test_invalid_specialist_jobs_are_rejected(name):
    plan, brief = _plan(BAD[name])
    with pytest.raises(MaestroError) as e:
        validate_plan(plan, brief, {"resume_same_job"})
    assert e.value.code == "invalid_plan", name


# --- the integrated flow -----------------------------------------------------------------------------

def test_plan_jobs_run_in_dependency_order_and_gate_completion(repo, monkeypatch):
    wrong = doc_out([claim(DOC_REF, sha(V1))], text="# 결과\n재개 테스트 20개가 통과했다.\n")  # a wrong number
    fixed = doc_out([claim(DOC_REF, sha(V1))], text="# 결과\n재개 테스트가 통과했다.\n")
    run_id, conn = plan_run(repo, monkeypatch, {
        "claude_lead": {"write": {"src/resume.py": V1}}, "strategic_advisor": ADVICE,
        "academic_writer#1": wrong, "academic_writer#2": fixed,
        "doc_review:claude_reviewer#1": {"findings": [FINDING]},              # claude catches the wrong number
        "operations_assistant": {"output": {"text": "42 changes"}}}, copy.deepcopy(GOOD))
    assert due(repo, conn, run_id, "before_implementation") == ["S-1"]
    assert due(repo, conn, run_id, "after_review") == ["S-1"]           # S-2 waits for S-1 and T-1, S-3 for T-1
    with pytest.raises(MaestroError):
        due(repo, conn, run_id, "later")
    out = run_job(repo, conn, run_id, "S-1")
    assert (out["status"], out["calls"]) == ("finished", 1)
    assert run_job(repo, conn, run_id, "S-1")["calls"] == 0             # idempotent: never re-called
    assert run_job(repo, conn, run_id, "S-2")["status"] == "waiting" and not invocations(conn, method="document")

    r = to_review(repo, conn, run_id)
    assert due(repo, conn, run_id, "after_tasks") == ["S-3"]
    assert due(repo, conn, run_id, "after_review") == ["S-2", "S-3"]

    out = run_job(repo, conn, run_id, "S-3")                            # optional ops with a literal number
    assert (out["status"], out["state"], out["calls"]) == ("exhausted", "blocked", 1)
    assert "S-3" not in {p["job_id"] for p in specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))}

    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"   # done waits for required S-2
    pending = specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))
    assert [p["job_id"] for p in pending] == ["S-2"] and pending[0]["status"] == "ready"

    out = run_job(repo, conn, run_id, "S-2")
    assert out["status"] == "finished" and out["revision"] == 2 and out["calls"] == 6, out
    assert state(conn, run_id) == "done"
    reviews_ = conn.execute("SELECT revision, reviewer, blocking, doc_sha256 FROM document_reviews WHERE job_id='S-2'"
                            " ORDER BY created_at, rowid").fetchall()
    assert [(x[0], x[1], x[2]) for x in reviews_] == [(1, "claude", 1), (1, "codex", 0), (2, "claude", 0),
                                                      (2, "codex", 0)]
    assert reviews_[2][3] == reviews_[3][3] != reviews_[0][3]           # both approve the same corrected text
    r2 = json.loads(conn.execute("SELECT request FROM specialist_jobs WHERE job_id='S-2'").fetchone()[0])
    blocking_ref = [i for i in r2["input_refs"] if i.startswith("run:specialists/S-2/r1/review-claude-")]
    assert blocking_ref and "blocking" in r2["feedback"] and r2["output"] == "docs/summary_ko.md"
    (first_doc, second_doc) = invocations(conn, method="document")
    assert "inputs/task/T-1/evidence.json" in first_doc["result"]["extra"]["packet"]
    evidence = json.loads(specialists._resolve(repo.root, conn, store.get_run(conn, run_id), "task:T-1")[1])
    assert evidence["validation"]["passed"] is True
    n = len(invocations(conn))
    for jid in ("S-1", "S-2", "S-3"):
        run_job(repo, conn, run_id, jid)
    assert len(invocations(conn)) == n and due(repo, conn, run_id, "after_review") == []
    listing = repo.flow("specialists", run_id)
    assert [(p["job_id"], p["status"]) for p in listing["plan_jobs"]] == [
        ("S-1", "finished"), ("S-2", "finished"), ("S-3", "exhausted")]


def test_a_required_failure_blocks_completion_and_an_optional_one_does_not(repo, monkeypatch):
    jobs = [job("S-1", "advice", required=True, budget=1), job("S-2", "advice", budget=1)]
    run_id, conn = plan_run(repo, monkeypatch, {"claude_lead": {"write": {"src/resume.py": V1}},
                                                "strategic_advisor": {"failure": "timeout"}}, jobs)
    r = to_review(repo, conn, run_id)
    for jid in ("S-1", "S-2"):
        out = run_job(repo, conn, run_id, jid)
        assert (out["status"], out["state"], out["calls"]) == ("exhausted", "failed", 1)
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"
    assert [p["job_id"] for p in specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))] == ["S-1"]
    assert run_job(repo, conn, run_id, "S-1")["calls"] == 0             # exhausted: no further calls


def test_a_blocking_review_without_budget_keeps_completion_blocked(repo, monkeypatch):
    jobs = [job("S-1", "document", depends_on=["T-1"], inputs=[DOC_REF], required=True, budget=3)]
    run_id, conn = plan_run(repo, monkeypatch, {"claude_lead": {"write": {"src/resume.py": V1}},
                                                "academic_writer": doc_out([claim(DOC_REF, sha(V1))]),
                                                "doc_review:codex_reviewer": {"findings": [FINDING]}}, jobs)
    r = to_review(repo, conn, run_id)
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"
    out = run_job(repo, conn, run_id, "S-1")
    assert (out["status"], out["gate"]["status"], out["calls"]) == ("exhausted", "failed", 3)
    assert state(conn, run_id) == "responding"
    assert specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))[0]["job_id"] == "S-1"


def test_an_unsupported_citation_fails_the_draft_and_a_corrected_one_passes(repo, monkeypatch):
    bad = doc_out([claim(DOC_REF, sha(V1), citation_ref="doi:10.0000/made-up")])
    jobs = [job("S-1", "document", depends_on=["T-1"], inputs=[DOC_REF], required=True, budget=4)]
    run_id, conn = plan_run(repo, monkeypatch, {"claude_lead": {"write": {"src/resume.py": V1}},
                                                "academic_writer#1": bad,
                                                "academic_writer#2": doc_out([claim(DOC_REF, sha(V1))])}, jobs)
    r = to_review(repo, conn, run_id)
    respond(repo, run_id, r["jobs"][0], [])
    out = run_job(repo, conn, run_id, "S-1")
    assert (out["status"], out["revision"], out["calls"]) == ("finished", 2, 4) and state(conn, run_id) == "done"
    req = json.loads(conn.execute("SELECT request FROM specialist_jobs WHERE job_id='S-1'").fetchone()[0])
    assert "claims_invalid" in req["feedback"]                         # the writer is told what to fix


def test_an_optional_failure_is_recorded_but_does_not_block(repo, monkeypatch):
    jobs = [job("S-1", "advice", budget=2)]
    run_id, conn = plan_run(repo, monkeypatch, {"claude_lead": {"write": {"src/resume.py": V1}},
                                                "strategic_advisor": {"failure": "timeout"}}, jobs)
    r = to_review(repo, conn, run_id)
    out = run_job(repo, conn, run_id, "S-1")
    assert (out["status"], out["revision"], out["calls"]) == ("exhausted", 2, 2)   # retried once within budget
    events = [t for (t,) in conn.execute("SELECT type FROM events WHERE run_id=? ORDER BY seq", (run_id,))]
    assert events.count("specialist_job_failed") == 2
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "done"


def test_a_refusal_before_any_call_is_recorded_once(repo, monkeypatch):
    jobs = [job("S-1", "advice", inputs=["run:no-such-artifact.json"], required=True, budget=3)]
    run_id, conn = plan_run(repo, monkeypatch, {"strategic_advisor": ADVICE}, jobs)
    out = run_job(repo, conn, run_id, "S-1")
    assert out["status"] == "exhausted" and "artifact_missing" in out["reason"] and out["calls"] == 0
    assert due(repo, conn, run_id, "after_review") == [] and not invocations(conn)
    assert run_job(repo, conn, run_id, "S-1")["calls"] == 0
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type='specialist_plan_job_refused'").fetchone()[0] == 1
    assert specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))[0]["job_id"] == "S-1"


def test_changed_evidence_invalidates_only_the_related_document(repo, monkeypatch):
    jobs = [job("S-1", "document", depends_on=["T-1"], inputs=[DOC_REF], required=True, budget=6),
            job("S-2", "document", inputs=["brief"], required=True)]
    run_id, conn = plan_run(repo, monkeypatch, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                                "claude_lead#2": {"write": {"src/resume.py": V2}},
                                                "review:codex_reviewer#1": {"findings": [FINDING]}}, jobs)
    brief_text = (repo.root / ".maestro" / "runs" / run_id / "brief-v1.json").read_text()
    brief_claim = claim("run:brief-v1.json", sha(brief_text))
    play(repo, academic_writer__1=doc_out([claim(DOC_REF, sha(V1))]), academic_writer__2=doc_out([brief_claim]),
         academic_writer__3=doc_out([claim(DOC_REF, sha(V2))]))
    r1 = to_review(repo, conn, run_id)
    assert [run_job(repo, conn, run_id, j)["status"] for j in ("S-1", "S-2")] == ["finished", "finished"]
    respond(repo, run_id, r1["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])
    r2 = to_review(repo, conn, run_id)                                  # a new candidate: S-1's evidence changed
    st = {p["job_id"]: p for p in specialists.plan_status(repo.root, conn, store.get_run(conn, run_id))}
    assert st["S-1"]["status"] == "revising" and st["S-1"]["gate"]["status"] == "stale"
    assert st["S-2"]["status"] == "finished"                            # its approvals still stand
    assert respond(repo, run_id, r2["jobs"][0], [])["state"] == "responding"
    before = len(invocations(conn, job_id="S-2-r1"))
    out = run_job(repo, conn, run_id, "S-1")
    assert (out["status"], out["revision"], out["calls"]) == ("finished", 2, 3) and state(conn, run_id) == "done"
    assert len(invocations(conn, job_id="S-2-r1")) == before


def test_the_manual_submit_command_still_works_beside_plan_jobs(repo, monkeypatch):
    run_id, conn = plan_run(repo, monkeypatch, {"strategic_advisor": ADVICE},
                            [job("S-1", "advice", when="before_implementation", budget=1)])
    out = submit(repo, run_id, job_id="S-5", kind="advice", purpose="manual")
    assert out["state"] == "done" and out["idempotent"] is False
    assert submit(repo, run_id, job_id="S-5", kind="advice", purpose="manual")["idempotent"] is True
    assert due(repo, conn, run_id, "before_implementation") == ["S-1"]  # the manual job is not a plan job
    assert run_job(repo, conn, run_id, "S-1")["status"] == "finished"
    with pytest.raises(MaestroError) as e:
        run_job(repo, conn, run_id, "S-5")
    assert e.value.code == "unknown_job"
