"""v0.4.5 review acceptance R03, R04, R05, R11, R13 (P0-2, P0-4, P0-5): a parked run asks its own question,
a Slack answer alone carries the run to done (the autopilot starts a detached drive; the test never calls
drive after the answer), "work resumed" is sent only once work really started, and nothing is recorded
as fixed before a later candidate proves it."""

import json
import time

import pytest

from maestro import autopilot, questions, reporting, store
from maestro.slack_bridge import Bridge, FakeTransport, enqueue

from acceptance import calls, drive, events, single, state
from test_review_loop import FINDING, V1, V2

SCENARIO = {"claude_lead#1": {"write": {"src/resume.py": V1}}, "codex_reviewer#1": {"findings": [FINDING]},
            "claude_lead#2": {"write": {"src/resume.py": V2}}}
TIGHT = {"max_review_rounds": 1, "max_review_calls": 1}
IDENT = {"workspace_id": "T0", "dm_channel": "D0", "approver_id": "U0"}


def slack(repo, conn):
    path = repo.root.parent / "slack-approver.json"
    path.write_text(json.dumps(IDENT))
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{path}"\n')
    return Bridge(repo.root, conn, FakeTransport())


def thread_reply(eid, text, ts):
    return {"type": "event_callback", "event_id": eid, "team_id": "T0",
            "event": {"type": "message", "channel": "D0", "user": "U0", "text": text, "ts": f"{eid}.1", "thread_ts": ts}}


def parked(repo):
    run_id, conn = single(repo, SCENARIO, budget=TIGHT)
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "review_budget_exhausted", out
    return run_id, conn, out


def wait_state(conn, run_id, want, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if state(conn, run_id) in want and not conn.execute(
                "SELECT 1 FROM continuations WHERE run_id=? AND state NOT IN ('done','cancelled')", (run_id,)).fetchone():
            return state(conn, run_id)
        time.sleep(0.2)
    raise AssertionError(f"run stayed {state(conn, run_id)}; continuations {autopilot.status(conn, run_id)}")


def test_r03_spent_budget_asks_one_answerable_question_linked_to_the_park_and_sends_one_dm(repo):
    run_id, conn, out = parked(repo)
    qs = questions.listing(conn, run_id)["questions"]
    assert len(qs) == 1
    q = qs[0]
    park = events(conn, run_id, "decision_required")[-1]
    seq = conn.execute("SELECT MAX(seq) FROM events WHERE run_id=? AND type='decision_required'", (run_id,)).fetchone()[0]
    assert q["question_id"] == out["outcome"]["question_id"] and q["park_seq"] == seq and q["state"] == "open"
    assert q["route"] == "human" and [b["task_id"] for b in q["blocks"]] == ["T-1"]
    assert [o.get("template") for o in q["options"]] == ["extra_review_round", "hold"]
    assert "F-01" in q["text"] and park["reason"] == "review_budget_exhausted"
    b = slack(repo, conn)
    assert b.sync() == 1 and b.flush()["sent"] == 1 and b.sync() == 0
    assert len(b.t.messages) == 1 and b.t.messages[0]["text"].startswith(f"{q['question_id']} · ")
    assert autopilot.tick(repo.root, conn, spawn=lambda *a: pytest.fail("parked: nothing to run"))["checkpoints"] == []


def test_r13_nothing_is_fixed_before_a_later_candidate_proves_it(repo):
    run_id, conn, _ = parked(repo)
    [resp] = [json.loads(r[0]) for r in conn.execute("SELECT doc FROM responses WHERE run_id=?", (run_id,))]
    assert [x["status"] for x in resp["responses"]] == ["accepted"]
    assert events(conn, run_id, "findings_fix_verified") == []
    assert all(x["status"] != "fixed" for r in conn.execute("SELECT doc FROM responses") for x in json.loads(r[0])["responses"])


def test_r04_r11_slack_answer_alone_resumes_the_run_to_done_once_with_redelivery(repo):
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    b = slack(repo, conn)
    b.sync(), b.flush()
    ts = questions._q(conn, run_id, qid)["slack_ts"]
    b.receive(thread_reply("E1", "이번 run만 한 번 더", ts))
    assert b.process()[0]["outcome"] == "applied"
    b.flush()
    texts = [m["text"] for m in b.t.messages]
    assert texts[-1].startswith(f"답변 접수: {qid} = A (후속 작업 대기") and not any("작업 재개" in t for t in texts)
    assert calls(conn, run_id, "claude_lead") == 1 and autopilot.status(conn, run_id)[0]["state"] == "pending"
    tick = autopilot.tick(repo.root, conn)                       # the service loop's step; no drive call here
    assert tick["drives"] == [run_id]
    b.receive(thread_reply("E1", "이번 run만 한 번 더", ts))       # Slack redelivers the same event
    assert b.process() == [] and autopilot.tick(repo.root, conn)["drives"] == []
    assert wait_state(conn, run_id, {"done"}) == "done"
    assert autopilot.tick(repo.root, conn)["drives"] == []        # nothing owed: no third call
    b.flush()
    texts = [m["text"] for m in b.t.messages]
    ack = next(i for i, t in enumerate(texts) if t.startswith("답변 접수"))
    resumed = [i for i, t in enumerate(texts) if t.startswith("작업 재개")]
    done = [i for i, t in enumerate(texts) if "완료" in t]
    assert len(resumed) == 1 and ack < resumed[0] < done[0]
    assert "T-1 구현 호출 시작" in texts[resumed[0]]
    assert calls(conn, run_id, "claude_lead") == 2 and calls(conn, run_id, "codex_reviewer") == 2
    started = events(conn, run_id, "continuation_started")
    lead2 = conn.execute("SELECT job_id FROM invocations WHERE run_id=? AND role='claude_lead' ORDER BY id",
                         (run_id,)).fetchall()[1][0]
    assert [e["job_id"] for e in started] == [lead2]                # the notice names the call that really started
    [cont] = autopilot.status(conn, run_id)
    assert cont["state"] == "done" and cont["detail"]["state"] == "done" and cont["detail"]["started"] is True
    fixed = events(conn, run_id, "findings_fix_verified")
    assert [(f["finding_id"], f["response"]) for f in fixed[0]["findings"]] == [("F-01", "accepted")]
    assert (repo.root / ".maestro" / "runs" / run_id / "result.md").is_file()


def test_r11_real_serve_loop_runs_the_autopilot_and_finishes(repo):
    pytest.importorskip("slack_sdk")
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope, run_serve
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    slack(repo, conn)
    web = FakeWeb()
    run_serve(repo, conn, web, FakeSocket(conn), pilot=True)          # posts the question
    parent = web.posted[0]["ts"]
    env = dm_envelope("Ev9", "이번 run만 한 번 더", thread_ts=parent)
    run_serve(repo, conn, web, FakeSocket(conn, [env], session="S2"), pilot=True)  # answer -> autopilot drive
    assert questions._q(conn, run_id, qid)["state"] == "answered"
    assert wait_state(conn, run_id, {"done"}) == "done"
    run_serve(repo, conn, web, FakeSocket(conn, [env], session="S3"), pilot=True)  # redelivery + flush
    assert calls(conn, run_id, "claude_lead") == 2                     # never a third implementation call
    texts = [p["text"] for p in web.posted]
    assert sum(t.startswith("작업 재개") for t in texts) == 1 and any("완료" in t for t in texts)


def test_r05_a_required_open_question_blocks_the_task_until_answered(repo):
    q_text = "출력 형식 변경에는 사전 승인이 필요하다. 바꿔도 되는가?"
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}},
                          brief_changes={"open_questions": [q_text]})
    [q] = questions.listing(conn, run_id)["questions"]
    assert q["text"] == q_text and q["state"] == "open" and state(conn, run_id) == "needs_decision"
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision" and calls(conn, run_id, "claude_lead") == 0
    from acceptance import answer
    assert answer(repo, conn, run_id, q["question_id"], {"answer": "바꿔도 된다"})["outcome"] == "applied"
    assert drive(repo, run_id)["state"] == "done" and calls(conn, run_id, "claude_lead") == 1


def test_r05_optional_open_question_does_not_block_and_unknown_task_ids_are_refused(repo):
    oq = {"id": "OQ-1", "text": "Nice to know: log format?", "required": False}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}},
                          brief_changes={"open_questions": [oq]})
    assert questions.listing(conn, run_id)["questions"] == [] and events(conn, run_id, "open_question_noted")
    assert drive(repo, run_id)["state"] == "done"
    rid = repo.flow("new", "--topic", "x")["run_id"]
    repo.flow("attach-request", rid, "--file", "-", stdin=b"x\n")
    brief = repo.json_file("brief-v2.json", run_id=rid,
                           open_questions=[{"id": "OQ-1", "text": "?", "required": True, "task_ids": ["T-9"]}])
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=rid)
    bad = repo.flow("submit", rid, "--brief", repo.save("b2.json", brief), "--plan", repo.save("p2.json", plan))
    assert bad["error"]["code"] == "invalid_plan" and store.get_run(conn, rid)["state"] == "draft"


def test_r05_plan_change_does_not_ask_an_answered_question_again_but_a_new_brief_does(repo):
    q_text = "Approve the new output format?"
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}},
                          brief_changes={"open_questions": [q_text]})
    [q] = questions.listing(conn, run_id)["questions"]
    from acceptance import answer
    answer(repo, conn, run_id, q["question_id"], {"answer": "yes"})
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2, routing_ref="routing-v2.json",
                          review_policy_ref="review-policy-v2.json")
    brief = repo.json_file("brief-v2.json", run_id=run_id, open_questions=[q_text])
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", brief), "--plan", repo.save("p.json", plan))
    assert out["open_questions"][0]["answered"] is True and len(questions.listing(conn, run_id)["questions"]) == 1
    brief3 = {**brief, "brief_version": 2}
    plan3 = {**plan, "plan_version": 3, "brief_version": 2, "routing_ref": "routing-v3.json",
             "review_policy_ref": "review-policy-v3.json"}
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", brief3), "--plan", repo.save("p.json", plan3))
    assert out["open_questions"][0]["state"] == "open" and state(conn, run_id) == "needs_decision"


def _finished_by_slack(repo, seed_final=False):
    run_id, conn, out = parked(repo)
    b = slack(repo, conn)
    b.sync(), b.flush()
    ts = questions._q(conn, run_id, out["outcome"]["question_id"])["slack_ts"]
    b.receive(thread_reply("E1", "이번 run만 한 번 더", ts))
    assert b.process()[0]["outcome"] == "applied"
    if seed_final:  # the periodic reporter got there first
        with store.tx(conn):
            enqueue(conn, f"report:{run_id}:final", run_id, None, "report", f"[{run_id}] done · run complete")
    assert autopilot.tick(repo.root, conn)["drives"] == [run_id]
    assert wait_state(conn, run_id, {"done"}) == "done"
    reporting.tick(repo.root, conn, run_id)
    return run_id, conn


@pytest.mark.parametrize("seed_final", [False, True])
def test_live_slack_finding_a_finished_run_is_announced_once(repo, seed_final):
    """Real Slack test 2026-12-21: the autopilot's "완료" and reporting's final report both went out."""
    run_id, conn = _finished_by_slack(repo, seed_final)
    ends = conn.execute("SELECT item_key FROM slack_outbox WHERE run_id=? AND kind='report'", (run_id,)).fetchall()
    assert len(ends) == 1, [e[0] for e in ends]
    assert ends[0][0] == (f"report:{run_id}:final" if seed_final else f"{run_id}:report:{run_id}:Q-2-human")
    assert conn.execute("SELECT 1 FROM reports WHERE run_id=? AND report_key='final'", (run_id,)).fetchone()
