"""P6 `flow watch` (read-only event stream) and `flow cancel`."""

from maestro import store
from maestro.cli import main

from test_questions import HUMAN, answer, ask, classify_as, count
from test_review_loop import setup_run


def test_watch_once_prints_every_event_and_changes_nothing(repo, capsys):
    run_id, conn = setup_run(repo, {})
    events = count(conn, "SELECT COUNT(*) FROM events WHERE run_id=?", run_id)
    before = store.last_seq(conn, run_id)
    capsys.readouterr()
    assert main(["watch", run_id, "--once"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == events and lines[0].split()[2] == "run_created"
    assert "draft->specified" in "\n".join(lines)
    assert main(["watch", run_id, "--once", "--from-seq", str(before)]) == 0        # reconnect: resume from seq
    assert capsys.readouterr().out == ""
    assert store.last_seq(conn, run_id) == before


def test_watch_follow_ends_on_a_terminal_run(repo, capsys, bounded_watch):
    run_id, conn = setup_run(repo, {})
    repo.flow("cancel", run_id)
    capsys.readouterr()
    assert main(["watch", run_id]) == 0
    assert capsys.readouterr().out.splitlines()[-1].split()[2] == "cancel"


def test_cancel_ends_questions_resumes_and_outbox_and_later_answers_apply_zero(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="x")
    with store.tx(conn):
        conn.execute("INSERT INTO slack_outbox (item_key, run_id, question_id, kind, text, state, created_at,"
                     " updated_at) VALUES ('k', ?, ?, 'question', 't', 'pending', 'n', 'n')", (run_id, q["question_id"]))
    out = repo.flow("cancel", run_id)
    assert out == {"ok": True, "run_id": run_id, "state": "cancelled", "questions_cancelled": 1,
                   "resumes_cancelled": 0, "outbox_cancelled": 1}
    late = answer(repo, run_id, q["question_id"], {"choice": "A"})
    assert late["outcome"] == "stale" and count(conn, "SELECT COUNT(*) FROM question_decisions") == 0
    again = repo.flow("cancel", run_id)
    assert again["error"]["code"] == "run_closed"


def test_cancel_drops_pending_resumes(repo):
    from maestro import questions
    run_id, conn = setup_run(repo, {})
    classify_as(repo, HUMAN, HUMAN)
    qa = ask(repo, run_id, issue="a", tasks=("W-1",))
    ask(repo, run_id, issue="b", tasks=("W-1",))
    answer(repo, run_id, qa["question_id"], {"choice": "A"})          # W-1 still waits on the other question
    assert repo.flow("cancel", run_id)["resumes_cancelled"] == 1
    assert questions.consume_resumes(repo.root, conn, run_id) == []
    assert repo.flow("questions", run_id)["resumes"][0]["state"] == "cancelled"
