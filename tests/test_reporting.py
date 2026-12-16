"""P6 reporting with a fake clock: one report per (run, interval), only on change, merged after sleep."""

from datetime import datetime, timedelta

from maestro import reporting, store

from test_questions import HUMAN, answer, ask, classify_as, count
from test_review_loop import V1, implement, respond, review, setup_run, wait_done


def at(conn, run_id, minutes):
    return datetime.fromisoformat(store.get_run(conn, run_id)["created_at"]) + timedelta(minutes=minutes)


def test_59_minutes_nothing_60_one_report_next_quiet_period_nothing(repo):
    """§7 '정기 보고와 조회'."""
    run_id, conn = setup_run(repo, {})
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 59)) is None
    rep = reporting.tick(repo.root, conn, run_id, at(conn, run_id, 60))
    assert rep["report_key"] == "periodic:1" and rep["changes"] > 0
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 61)) is None      # same interval
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 120)) is None     # nothing changed
    assert count(conn, "SELECT COUNT(*) FROM reports") == 1
    assert count(conn, "SELECT COUNT(*) FROM slack_outbox WHERE kind='report'") == 1


def test_missed_intervals_merge_and_a_restart_does_not_reschedule(repo):
    run_id, conn = setup_run(repo, {})
    reporting.tick(repo.root, conn, run_id, at(conn, run_id, 60))
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="slept through this", tasks=("W-1",))
    answer(repo, run_id, q["question_id"], {"choice": "A"})
    rep = reporting.tick(repo.root, conn, run_id, at(conn, run_id, 5 * 60 + 3))       # woke up 4 periods later
    assert rep["report_key"] == "periodic:5"
    assert rep["resolved_questions"] == [{"question_id": q["question_id"], "source": "human", "choice": "A"}]
    assert rep["completed"]["tasks_resumed"] == 1
    conn2 = store.connect(repo.root / ".maestro")                                     # "restart"
    assert reporting.tick(repo.root, conn2, run_id, at(conn2, run_id, 5 * 60 + 30)) is None
    assert count(conn2, "SELECT COUNT(*) FROM reports") == 2


def test_polls_and_messages_are_not_changes(repo):
    run_id, conn = setup_run(repo, {})
    reporting.tick(repo.root, conn, run_id, at(conn, run_id, 60))
    with store.tx(conn):
        store.append_event(conn, run_id, "review_polled", {"job_id": "j"})
        store.append_event(conn, run_id, "slack_message", {"kind": "status"})
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 120)) is None


def test_on_demand_report_does_not_move_the_cursor(repo):
    run_id, conn = setup_run(repo, {})
    out = repo.flow("report", run_id)
    assert out["changes"] > 0 and out["text"].startswith(f"[{run_id}]")
    assert count(conn, "SELECT COUNT(*) FROM reports") == 0
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 60))["report_key"] == "periodic:1"


def test_decision_requests_and_open_questions_are_in_the_summary(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="budget")
    s = repo.flow("report", run_id)
    assert [d["question_id"] for d in s["decisions_needed"]] == [q["question_id"]]
    assert s["in_progress"]["waiting_tasks"] == {"T-1": [q["question_id"]]}
    assert f"needs your decision: {q['question_id']}" in s["text"]


def test_final_result_is_immediate_and_cancelled_runs_stop(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [])["state"] == "done"
    final = reporting.tick(repo.root, conn, run_id, at(conn, run_id, 1))                 # no waiting for 60 min
    assert final["report_key"] == "final" and final["completed"]["run_done"]
    assert reporting.tick(repo.root, conn, run_id, at(conn, run_id, 600)) is None
    run2, _ = setup_run(repo, {})
    repo.flow("cancel", run2)
    assert reporting.tick(repo.root, conn, run2, at(conn, run2, 60)) is None
