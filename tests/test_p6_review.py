"""Regression tests for the 30 items of the independent P6 review (fake only, no Slack, no models)."""

import json

import pytest

from maestro import MaestroError, integration, packets, questions, reviews, store
from maestro.cli import main
from maestro.slack_bridge import Bridge, FakeTransport

from fixtures.p4_ctx.helpers import pem_header
from test_questions import (DELEGATE, HUMAN, answer, ask, budget_exhausted_run, classify_as, committed_decision,
                            count, document, resumed_events)
from test_review_loop import FINDING, V1, V2, implement, respond, review, setup_run, wait_done
from test_slack_bridge import TOKEN, asked, bridge, button, msg
from test_p7_parallel import delegation


def workers(repo, conn, run_id, *ids):
    """Read-only workers of T-1 the runtime recorded (a question may name only those)."""
    for w in ids:
        integration.delegate(repo.root, conn, run_id, delegation(w, "T-1", []))


def other_conn(repo):
    return store.connect(repo.root / ".maestro")


def cancel_elsewhere(repo, run_id):
    c = other_conn(repo)
    with store.tx(c):
        store.apply_transition(c, run_id, "cancel", {"by": "test"})


def state(conn, run_id):
    return store.get_run(conn, run_id)["state"]


def q_row(conn, run_id, qid):
    return questions._q(conn, run_id, qid)


# 1
def test_resume_keys_are_per_run(repo):
    runs = []
    for i in range(2):
        run_id, conn = setup_run(repo, {"chief_orchestrator": {"classification": HUMAN}, "unused": i})
        qid = ask(repo, run_id, issue="same id in both runs")["question_id"]
        runs.append((run_id, conn, qid))
    assert runs[0][2] == runs[1][2]                                     # both Q-2
    for run_id, conn, qid in runs:
        out = answer(repo, run_id, qid, {"choice": "A"})
        assert out["outcome"] == "applied", out
        assert [r["task_id"] for r in out["resumed"]] == ["T-1"], out
    assert count(runs[0][1], "SELECT COUNT(*) FROM resumes") == 2


# 2
def test_replaying_a_committed_answer_still_resumes(repo, monkeypatch):
    run_id, conn = budget_exhausted_run(repo)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="more rounds", checkpoint=True)["question_id"]
    real = questions.consume_resumes
    monkeypatch.setattr(questions, "consume_resumes", lambda *a: (_ for _ in ()).throw(SystemExit("crash")))
    with pytest.raises(SystemExit):
        answer(repo, run_id, qid, {"choice": "A"})
    monkeypatch.setattr(questions, "consume_resumes", real)
    replay = answer(repo, run_id, qid, {"choice": "A"})                  # the same answer delivered again
    assert replay["duplicate"] and [r["task_id"] for r in replay["resumed"]] == ["T-1"]
    assert replay["run_state"] == "implementing"


# 3, 4
def test_answering_the_last_question_lets_a_responding_run_complete(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="worker question", tasks=("W-1",))["question_id"]   # a worker id, not a plan task
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "responding"         # 4: W-1 still waits
    assert answer(repo, run_id, qid, {"choice": "A"})["run_state"] == "done"         # 3: re-evaluated


# 5
def test_spec_change_supersedes_old_questions(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    review(repo, run_id)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="about T-1")["question_id"]
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, plan_version=2, routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
    repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
              "--plan", repo.save("p2.json", plan))
    assert q_row(conn, run_id, qid)["state"] == "superseded" and questions.blocked_tasks(conn, run_id) == {}
    out = answer(repo, run_id, qid, {"choice": "A"})
    assert out["outcome"] == "stale" and "superseded" in out["reason"]


# 6
def test_answered_or_other_candidate_threads_are_never_reused(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    classify_as(repo, HUMAN, HUMAN, HUMAN)
    workers(repo, conn, run_id, "W-1", "W-2", "W-3")
    a = ask(repo, run_id, issue="same issue", tasks=("W-1",), task_id="T-1")
    answer(repo, run_id, a["question_id"], {"choice": "A"})
    b = ask(repo, run_id, issue="same issue", tasks=("W-2",), task_id="T-1")
    assert not b["merged"] and b["question_id"] != a["question_id"] and b["state"] == "open"
    implement(repo, conn, run_id)
    review(repo, run_id)                                                # a candidate now exists
    c = ask(repo, run_id, issue="same issue", tasks=("W-3",), task_id="T-1")
    assert not c["merged"] and c["question_id"] not in (a["question_id"], b["question_id"])


# 7
def test_no_candidate_then_a_candidate_is_stale(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    classify_as(repo, HUMAN)
    workers(repo, conn, run_id, "W-1")
    qid = ask(repo, run_id, issue="before any candidate", tasks=("W-1",), task_id="T-1")["question_id"]
    assert q_row(conn, run_id, qid)["candidate_id"] is None
    implement(repo, conn, run_id)
    review(repo, run_id)
    out = answer(repo, run_id, qid, {"choice": "A"})
    assert out["outcome"] == "stale" and "candidate" in out["reason"]


# 8
def test_worker_question_checks_its_own_task_candidate(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    review(repo, run_id)                                                # T-1 has a candidate
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="worker", tasks=("W-1",))["question_id"]
    assert answer(repo, run_id, qid, {"choice": "A"})["outcome"] == "applied"


# 9
def test_registration_rechecks_the_run_inside_its_transaction(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    real_tx, fired = store.tx, []

    def tx(c):
        if not fired:  # "paused before BEGIN IMMEDIATE": another process cancels now
            fired.append(1)
            cancel_elsewhere(repo, run_id)
        return real_tx(c)
    monkeypatch.setattr(store, "tx", tx)
    out = ask(repo, run_id, issue="late")
    assert out["error"]["code"] == "invalid_state"
    assert count(conn, "SELECT COUNT(*) FROM questions") == 0


# 10
def test_classification_commit_rechecks_the_candidate(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    classify_as(repo, document(d))
    real = questions._call_classifier

    def slow(*a):
        out = real(*a)
        c = other_conn(repo)  # a candidate for T-1 is recorded while the classifier was thinking
        with store.tx(c):
            c.execute("INSERT INTO candidates VALUES (?, 1, 'T-1', 'cand-x', 'sha', 'base', 'p', 99, 'now')", (run_id,))
        return out
    monkeypatch.setattr(questions, "_call_classifier", slow)
    workers(repo, conn, run_id, "W-1")
    q = ask(repo, run_id, issue="raced", tasks=("W-1",), task_id="T-1")
    assert q["state"] == "open" and q["route"] == "unclassified" and "changed during classification" in q["route_detail"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


# 11, 12, 13
def test_tampered_conflicting_and_container_citations_go_to_a_person(repo):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    conn.execute("UPDATE decisions SET content=replace(content, 'after the run is saved', 'whenever') WHERE"
                 " decision_id=?", (d["decision_id"],))                  # 11: content changed, digest kept
    d2, d3 = (committed_decision(conn, "Use tabs for indentation everywhere."),
              committed_decision(conn, "Use spaces for indentation everywhere."))   # 12: same scope
    conflict = {"route": "document", "answer": "indent", "refs": [document(d2)["refs"][0], document(d3)["refs"][0]]}
    quote = "storage format and internal function layout"
    container = {"route": "delegate", "answer": "lead", "refs": [{"kind": "brief", "version": 1,
                                                                   "section": "delegated_decisions", "quote": quote}]}
    missing = {"route": "delegate", "answer": "lead", "refs": [{"kind": "brief", "version": 1,
                                                                 "section": "delegated_decisions.5", "quote": quote}]}
    classify_as(repo, document(d), conflict, container, missing)
    details = [ask(repo, run_id, issue=f"i{n}", tasks=("W-1",)) for n in range(4)]
    assert [(q["route"], q["state"]) for q in details] == [("human", "open")] * 4, [q["route"] for q in details]
    assert "sha256" in details[0]["route_detail"] and "conflict" in details[1]["route_detail"]
    assert "delegated_decisions.N" in details[2]["route_detail"]
    assert "delegated_decisions.5" in details[3]["route_detail"]


# 14
def test_delegate_answer_rechecks_its_citations(repo):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    classify_as(repo, {"route": "delegate", "answer": "lead", "refs": DELEGATE["refs"] + document(d)["refs"]})
    qid = ask(repo, run_id, issue="storage", tasks=("W-1",))["question_id"]
    assert q_row(conn, run_id, qid)["route"] == "delegate"
    committed_decision(conn, "Newer.", supersedes=d["decision_id"])
    out = answer(repo, run_id, qid, {"answer": "JSON lines"})
    assert out["outcome"] == "stale" and "delegation no longer valid" in out["reason"]


# 15, 16, 17
def test_option_changes_bump_the_version_and_bad_options_are_refused(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="x", tasks=("W-1",), options=[{"id": "A", "label": "old meaning"}])
    assert q["option_version"] == 2                       # the classifier's options are added, never replace
    assert q["options"] == [{"id": "A", "label": "old meaning"}] + questions.expand_options(HUMAN["options"], start=1)
    dup = ask(repo, run_id, issue="y", options=[{"id": "A", "label": "Approve"}, {"id": "A", "label": "Decline"}])
    assert [o["id"] for o in dup["options"]] == ["A", "B"]           # the runtime assigns the ids
    for aliases in ("approve", ["p"], [""], [1]):
        bad = ask(repo, run_id, issue="z", options=[{"id": "A", "label": "Approve", "aliases": aliases}])
        assert bad["error"]["code"] == "invalid_question"


# 18
def test_the_whole_private_key_block_is_redacted(repo):
    run_id, conn = setup_run(repo, {})
    key = pem_header() + "\nMIIEsecretbody\nmoresecret\n" + pem_header().replace("BEGIN", "END")
    text = f"log:\n{key}\nafter"
    assert questions.redact(text) == "log:\n[REDACTED]\nafter"
    assert packets.has_secret(text) and packets.has_secret(pem_header() + "\nMIIE")   # packets still block
    ask(repo, run_id, text=text, tasks=("W-1",))
    prompt = json.loads(conn.execute("SELECT result FROM invocations WHERE method='classify'").fetchone()[0])["extra"]["packet"]["question.json"]
    assert "MIIEsecretbody" not in prompt and "moresecret" not in prompt


# 19
def test_unrelated_answer_does_not_resume_a_needs_user_park(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "needs_user"}])["state"] == \
        "needs_decision"
    classify_as(repo, HUMAN, HUMAN)
    workers(repo, conn, run_id, "W-1")
    unrelated = ask(repo, run_id, issue="worker detail", tasks=("W-1",), task_id="T-1")["question_id"]
    resolved = "SELECT COUNT(*) FROM events WHERE type='decision_resolved'"
    assert answer(repo, run_id, unrelated, {"choice": "A"})["run_state"] == "needs_decision"
    assert count(conn, resolved) == 0                                   # not even resumed and re-parked
    linked = ask(repo, run_id, issue="the finding", checkpoint=True)["question_id"]
    answer(repo, run_id, linked, {"choice": "A"}, "b.json")
    assert count(conn, resolved) == 1


# 20
def test_a_pending_response_is_runnable_work(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert state(conn, run_id) == "responding"
    classify_as(repo, HUMAN)
    assert ask(repo, run_id, issue="while responding")["run_state"] == "responding"


# 21, 22, 23, 27
@pytest.mark.parametrize("make", [
    lambda run_id, qid, ts: msg("E1", "이번 run만 한 번 더", ts, edited={"user": "U0", "ts": "1"}),
    lambda run_id, qid, ts: {**msg("E2", "이번 run만 한 번 더", ts), "event": {
        **msg("E2", "이번 run만 한 번 더", ts)["event"], "type": "app_mention"}},
    lambda run_id, qid, ts: {**button(run_id, qid, "A", ts), "user": {"id": "U0", "is_bot": True}},
    lambda run_id, qid, ts: {**button(run_id, qid, "A", ts), "actions": [
        {**button(run_id, qid, "A", ts)["actions"][0], "bot_id": "B1"}]},
])
def test_edits_other_events_and_bot_buttons_never_decide(repo, make):
    b = bridge(repo, other_conn(repo))
    run_id, conn, qid, ts = asked(repo, b)
    b.receive(make(run_id, qid, ts))
    assert b.process()[0]["outcome"] == "ignored"
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


def test_unposted_question_cannot_be_decided_and_malformed_events_do_not_block(repo):
    run_id, conn = setup_run(repo, {})
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="never posted")["question_id"]
    no_ts = button(run_id, qid, "A", None)
    del no_ts["message"]["ts"]
    b.receive(no_ts)                                                     # 23
    bad = button(run_id, qid, "A", "x", action_ts="1")
    bad["actions"][0]["value"] = f"{run_id}|{qid}|not-a-number|A"
    b.receive(bad)                                                       # 27
    b.receive(msg("E8", 123))                                            # 27: text is not a string
    b.receive(msg("E9", "보고"))
    assert [r["outcome"] for r in b.process()] == ["ignored", "invalid", "invalid", "status"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


# 25
def test_cancel_still_tells_the_approver_a_late_answer_was_not_applied(repo):
    b = bridge(repo, other_conn(repo))
    run_id, conn, qid, ts = asked(repo, b)
    repo.flow("cancel", run_id)
    b.receive(msg("E1", "이번 run만 한 번 더", ts))
    assert b.process()[0]["outcome"] == "stale"
    b.flush()
    assert "적용하지 않았습니다" in b.t.messages[-1]["text"]


# 26
def test_crash_after_post_is_reconciled_not_reposted_and_flushers_do_not_race(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    ask(repo, run_id, issue="x")
    b.sync()
    real_set = Bridge._set
    monkeypatch.setattr(Bridge, "_set", lambda *a: (_ for _ in ()).throw(SystemExit("crash after post")))
    with pytest.raises(SystemExit):
        b.flush()
    monkeypatch.setattr(Bridge, "_set", real_set)
    b2 = Bridge(repo.root, other_conn(repo), b.t)                       # restart, same Slack
    assert b2.flush()["sent"] == 0 and len(b.t.messages) == 1           # a fresh claim: maybe still posting
    conn.execute("UPDATE slack_outbox SET updated_at='2000-01-01T00:00:00+00:00' WHERE state='sending'")  # lease over
    assert b2.flush()["sent"] == 1 and len(b.t.messages) == 1

    class Racing(FakeTransport):  # while A posts, B flushes too
        def post(self, *a):
            if not self.messages:
                assert Bridge(repo.root, other_conn(repo), self).flush()["sent"] == 0
            return super().post(*a)
    classify_as(repo, HUMAN)
    ask(repo, run_id, issue="y", tasks=("W-1",))
    b3 = Bridge(repo.root, other_conn(repo), Racing())
    b3.sync()
    b3.flush()
    assert len(b3.t.messages) == 1


# 28
def test_decide_reads_stdin_once(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="x", tasks=("W-1",))["question_id"]
    assert repo.flow("decide", run_id, "--question", qid, "--file", "-", stdin=b'{"hold": true}')["outcome"] == "held"
    assert repo.flow("decide", run_id, "--question", qid, "--file", "-", stdin=b'{"choice": "A"}')["outcome"] == "applied"


# 29
def test_watch_prints_the_terminal_event(repo, capsys, monkeypatch, bounded_watch):
    run_id, conn = setup_run(repo, {})
    real, fired = questions.redact, []

    def redact(text):  # the run is cancelled elsewhere while watch is printing
        if not fired:
            fired.append(1)
            cancel_elsewhere(repo, run_id)
        return real(text)
    monkeypatch.setattr(questions, "redact", redact)
    capsys.readouterr()
    assert main(["watch", run_id]) == 0
    assert capsys.readouterr().out.splitlines()[-1].split()[2] == "cancel"


# 30
@pytest.mark.parametrize("run", ["r-0; rm -rf ~", "--help", "r-000000000000 && curl x", "$(id)"])
def test_start_refuses_unsafe_run_values(repo, run):
    out = repo.flow("start", "--dry-run", f"--run={run}")
    assert out["error"]["code"] == "unknown_run"


def test_start_quotes_what_it_types(repo, monkeypatch):
    from maestro import terminal
    monkeypatch.setattr(terminal, "FLOW", "./dev/my flow")
    cmds = [c[-2] for c in terminal.start(repo.root, "r-000000000000", dry_run=True)["commands"] if c[1] == "send-keys"]
    assert "'./dev/my flow' watch r-000000000000" in cmds
