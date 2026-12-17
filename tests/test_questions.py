"""P6 question box: ask/questions/decide --question, routing, per-task waiting, resume keys (fake only)."""

import json
import subprocess
from pathlib import Path

import pytest

from maestro import decisions, questions, reviews, store

from test_review_loop import FINDING, V1, V2, implement, respond, review, setup_run, wait_done

BUDGET_OPTIONS = [{"id": "A", "template": "extra_review_round"}, {"id": "B", "template": "hold"}]
HUMAN = {"route": "human", "options": BUDGET_OPTIONS, "recommendation": "A",
         "reason": "같은 재현 테스트로 수정 여부를 확인할 수 있습니다"}
SAVE = [{"label": "save first, then close"}, {"label": "close right away"}]
DELEGATE = {"route": "delegate", "answer": "the lead picks the storage format",
            "refs": [{"kind": "brief", "version": 1, "section": "delegated_decisions.0",
                      "quote": "storage format and internal function layout"}]}


def committed_decision(conn, text="Close the terminal window only after the run is saved.", supersedes=None,
                       scope="global"):
    """A decision committed for real to the latest run's lead branch (created at the run's base if
    missing): citations check the history of the branch the run builds on."""
    run = conn.execute("SELECT run_id, base_sha FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
    branch = "main"
    if run is not None:
        branch = f"maestro/{run['run_id']}/T-1"
        subprocess.run(["git", "branch", branch, run["base_sha"]], cwd=Path.cwd(), capture_output=True)  # or exists
    did = decisions.new_decision_id()
    content = decisions.render(did, scope, text, "user said so", "chat", supersedes=supersedes)
    decisions.record(conn, branch, content, decision_id=did)
    decisions.mark(conn, did, decisions.commit_decision(Path.cwd(), branch, did, content))
    return decisions.get(conn, did)


def document(d, section="Decision"):
    quote = (questions._decision_section(d["content"], section) or "no such section in this decision")[:80]
    return {"route": "document", "answer": "save first, then close", "choice": "A",
            "refs": [{"kind": "decision", "id": d["decision_id"], "section": section, "sha256": d["content_sha256"],
                      "quote": quote}]}


def classify_as(repo, *steps):
    """Classifier (Neon, fake) answers for the next questions, in order."""
    path = repo.root / "orchestration" / "scenario.json"
    doc = json.loads(path.read_text())
    doc = {k: v for k, v in doc.items() if not k.startswith(questions.CLASSIFIER_ROLE)}
    start = 1 + sum(1 for _ in store.connect(repo.root / ".maestro").execute(
        "SELECT 1 FROM invocations WHERE method='classify'"))
    for i, step in enumerate(steps):
        doc[f"{questions.CLASSIFIER_ROLE}#{start + i}"] = {"classification": step}
    path.write_text(json.dumps(doc))


def ask(repo, run_id, issue="budget", tasks=("T-1",), asker="claude_lead", **kw):
    doc = {"asker": asker, "issue": issue, "text": kw.pop("text", f"question about {issue}"),
           "blocked_tasks": [{"task_id": t, "resume_point": "implementing"} for t in tasks], **kw}
    return repo.flow("ask", run_id, "--file", repo.save("q.json", doc))


def answer(repo, run_id, qid, doc, name="a.json"):
    return repo.flow("decide", run_id, "--question", qid, "--file", repo.save(name, doc))


def count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def resumed_events(conn, run_id):
    return [{k: v for k, v in json.loads(r[0]).items() if k != "runtime"} for r in conn.execute("SELECT payload FROM events WHERE run_id=? AND type='task_resumed'"
                                                   " ORDER BY seq", (run_id,))]


def test_three_questions_only_the_budget_one_needs_a_person(repo):
    """§7 '질문 세 건, Slack 질문 한 건' (question box side; Slack delivery in test_slack_bridge)."""
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    classify_as(repo, document(d), DELEGATE, HUMAN)
    q1 = ask(repo, run_id, issue="window close", tasks=("W-1",), asker="claude_worker", options=SAVE)
    q2 = ask(repo, run_id, issue="internal storage", tasks=("W-2",), asker="claude_worker")
    q3 = ask(repo, run_id, issue="review budget", tasks=("T-1",))
    # Q-1 is the brief's clarification id: the box never reuses it
    assert [q1["question_id"], q2["question_id"], q3["question_id"]] == ["Q-2", "Q-3", "Q-4"]
    assert (q1["state"], q1["route"], q1["resolution_source"]) == ("answered", "document", "document")
    assert (q2["state"], q2["route"]) == ("open", "delegate")
    assert (q3["state"], q3["route"]) == ("open", "human")
    assert q3["run_state"] == "needs_decision"                     # the only plan task waits on a person
    assert resumed_events(conn, run_id) == [{"task_id": "W-1", "resume_keys": [f"{run_id}:Q-2-document:W-1"],
                                             "resume_point": "implementing"}]
    lead = answer(repo, run_id, "Q-3", {"answer": "JSON lines; one file per run"})
    assert (lead["outcome"], lead["resolution_source"]) == ("applied", "delegate")
    listing = repo.flow("questions", run_id)
    assert [q["route"] for q in listing["questions"] if q["route"] == "human"] == ["human"]
    assert listing["waiting_tasks"] == {"T-1": ["Q-4"]}
    assert repo.flow("status", run_id)["next_command"].endswith(f"decide {run_id} --question Q-4 --file FILE")


@pytest.mark.parametrize("case", ["uncited", "superseded_decision", "conflict", "old_brief", "missing_section",
                                  "delegate_without_basis"])
def test_documents_never_resolve_a_question_on_bad_grounds(repo, case):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    cls = {"uncited": {"route": "document", "answer": "x", "refs": []},
           "conflict": {**document(d), "conflict": True},
           "old_brief": {"route": "document", "refs": [{"kind": "brief", "version": 0, "section": "goal"}]},
           "missing_section": document(d, section="Nope"),
           "delegate_without_basis": {"route": "delegate", "refs": [{"kind": "brief", "version": 1, "section": "goal"}]},
           }.get(case)
    if case == "superseded_decision":
        committed_decision(conn, "Newer rule.", supersedes=d["decision_id"])
        cls = document(d)
    classify_as(repo, cls)
    q = ask(repo, run_id, issue=case, tasks=("W-1",))
    assert (q["state"], q["route"], q["resolution_source"]) == ("open", "human", None)
    assert "rejected" in q["route_detail"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


def test_same_issue_is_one_thread_with_every_asker_and_task(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    a = ask(repo, run_id, issue="exit path", tasks=("W-1",), asker="claude_worker", scope="T-1")
    b = ask(repo, run_id, issue="exit path", tasks=("W-2",), asker="codex_lead", scope="T-1")
    c = ask(repo, run_id, issue="exit path", tasks=("W-3",), asker="codex_lead", scope="T-9")  # other scope
    assert b["merged"] and b["question_id"] == a["question_id"]
    assert b["askers"] == ["claude_worker", "codex_lead"]
    assert [x["task_id"] for x in b["blocks"]] == ["W-1", "W-2"]
    assert c["question_id"] != a["question_id"] and count(conn, "SELECT COUNT(*) FROM questions") == 2


def test_only_the_asking_task_waits_and_two_questions_both_gate_a_task(repo):
    """§7 '작업별 대기'."""
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN, HUMAN)
    qa = ask(repo, run_id, issue="a", tasks=("W-1",))
    qb = ask(repo, run_id, issue="b", tasks=("W-1",))
    st = repo.flow("status", run_id)
    assert st["waiting_tasks"] == {"W-1": [qa["question_id"], qb["question_id"]]}
    assert st["state"] == "specified"                    # W-2 / the plan task still runnable: no parking
    held = answer(repo, run_id, qa["question_id"], {"choice": "B"})
    assert held["outcome"] == "held" and resumed_events(conn, run_id) == []
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0   # hold: approvals 0
    first = answer(repo, run_id, qa["question_id"], {"choice": "A"}, "a2.json")   # re-decided from hold
    assert first["outcome"] == "applied" and first["resumed"] == []      # W-1 still waits on qb
    second = answer(repo, run_id, qb["question_id"], {"choice": "A"}, "a3.json")
    assert [r["task_id"] for r in second["resumed"]] == ["W-1"]
    assert len(resumed_events(conn, run_id)) == 1


def budget_exhausted_run(repo):
    run_id, conn = setup_run(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                    "claude_lead#2": {"write": {"src/resume.py": V2}},
                                    "codex_reviewer#1": {"findings": [FINDING]}},
                             budget={"max_review_rounds": 1, "max_review_calls": 1})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])["state"] == "needs_decision"
    return run_id, conn


def test_budget_extension_resumes_exactly_once_from_the_checkpoint(repo):
    """§7 '되묻기·사람의 결정·재개' (terminal side): one more round, recorded, resumed once."""
    run_id, conn = budget_exhausted_run(repo)
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="one more review round", checkpoint=True)
    plan = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))
    assert reviews._limits(conn, run_id, plan)[0] == 1
    out = answer(repo, run_id, q["question_id"], {"choice": "A"})
    assert out["outcome"] == "applied" and out["run_state"] == "implementing"   # rework from the checkpoint
    assert reviews._limits(conn, run_id, plan)[0] == 2
    same = answer(repo, run_id, q["question_id"], {"choice": "A"}, "again.json")   # same answer re-sent
    assert same["duplicate"] and same["decision_id"] == out["decision_id"]
    dup = answer(repo, run_id, q["question_id"], {"choice": "B"}, "other.json")    # a later, different answer
    assert dup["outcome"] == "duplicate" and dup["decision_id"] == out["decision_id"] and dup["choice"] == "A"
    assert len(resumed_events(conn, run_id)) == 1 and reviews._limits(conn, run_id, plan)[0] == 2
    decision = json.loads((repo.root / ".maestro" / "runs" / run_id / out["path"]).read_text())
    assert decision["option"]["id"] == "A" and decision["option_version"] == 2   # v1: no options; v2: classifier
    implement(repo, conn, run_id)                                                # the run really continues
    assert review(repo, run_id)["round"] == 2


def test_restart_right_after_the_commit_resumes_once(repo, monkeypatch):
    run_id, conn = budget_exhausted_run(repo)
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="one more review round", checkpoint=True)
    real = questions.consume_resumes
    monkeypatch.setattr(questions, "consume_resumes", lambda *a: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        answer(repo, run_id, q["question_id"], {"choice": "A"})
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 1   # the decision committed
    monkeypatch.setattr(questions, "consume_resumes", real)
    out = repo.flow("resume", run_id)                                     # a new process picks the key up
    assert [r["task_id"] for r in out["resumed_tasks"]] == ["T-1"]
    assert repo.flow("resume", run_id)["resumed_tasks"] == []
    assert len(resumed_events(conn, run_id)) == 1
    assert store.get_run(conn, run_id)["state"] == "implementing"


def test_answers_after_spec_change_candidate_change_or_cancel_apply_zero_times(repo):
    """§7 '중복·오래된 답·권한' (stale part)."""
    # spec/plan change
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="x", tasks=("W-1",))
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2, routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
    plan["tasks"][0].update(owner="claude", reviewer="codex")
    repo.flow("submit", run_id, "--brief", repo.save("brief.json", repo.json_file("brief-v2.json", run_id=run_id)),
              "--plan", repo.save("plan2.json", plan))
    out = answer(repo, run_id, q["question_id"], {"choice": "A"})
    assert out["outcome"] == "stale" and "superseded" in out["reason"]
    # cancel
    classify_as(repo, HUMAN)
    q2 = ask(repo, run_id, issue="y", tasks=("W-1",))
    assert repo.flow("cancel", run_id)["questions_cancelled"] == 1   # q2; the old one was superseded
    out = answer(repo, run_id, q2["question_id"], {"choice": "A"})
    assert out["outcome"] == "stale" and "cancelled" in out["reason"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0
    assert count(conn, "SELECT COUNT(*) FROM resumes") == 0


def test_candidate_change_makes_an_answer_stale(repo):
    run_id, conn = setup_run(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                    "claude_lead#2": {"write": {"src/resume.py": V2}},
                                    "codex_reviewer#1": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="about candidate 1")
    assert q["candidate_id"] == r["candidate_id"] and q["run_state"] == "reviewing"   # a live review: no parking
    wait_done(repo, run_id, r["job_id"])
    respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"   # the question blocks T-1: no headless lead call,
    (wt / "src" / "resume.py").write_text(V2)                    # so the lead commits by hand meanwhile
    subprocess.run(["git", "commit", "-qam", "v2"], cwd=wt, check=True, capture_output=True)
    assert review(repo, run_id)["candidate_id"] != r["candidate_id"]
    out = answer(repo, run_id, q["question_id"], {"choice": "A"})
    assert out["outcome"] == "stale" and "candidate" in out["reason"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


def test_required_question_blocks_completion(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    classify_as(repo, HUMAN)
    ask(repo, run_id, issue="must ask first")
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"      # not done while it waits


def test_real_mode_unconfigured_neon_is_unclassified_and_makes_no_model_call(repo):
    run_id, conn = setup_run(repo, {}, adapters="real")                  # fixture: neon model_id is null
    q = ask(repo, run_id)
    assert q["route"] == "unclassified" and "unconfigured" in q["route_detail"]
    assert count(conn, "SELECT COUNT(*) FROM invocations") == 0
    assert q["run_state"] == "needs_decision"


def test_classifier_input_is_redacted(repo):
    run_id, conn = setup_run(repo, {})
    token = "xoxb-" + "1234567890-FAKEFAKEFAKE"
    ask(repo, run_id, text=f"the log says token {token}; is that a problem?")
    res = json.loads(conn.execute("SELECT result FROM invocations WHERE method='classify'").fetchone()[0])
    sent = res["extra"]["packet"]["question.json"]                       # the model's input file
    assert token not in json.dumps(res["extra"]) and "[REDACTED]" in sent
