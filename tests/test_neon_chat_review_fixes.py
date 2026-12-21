"""Regression tests for the independent Codex review of ADR-0020 (2026-12-21): each fails on ef17148."""

import json

import pytest

from maestro import neon_chat, questions, reviews, slack_bridge, store

from acceptance import single, drive
from test_acceptance_hitl import SCENARIO, TIGHT, parked, thread_reply
from test_neon_chat import talk, top

VOICE = {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요."}}}


def posted_question(repo, extra):
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    b = talk(repo, conn, {**VOICE, **extra(run_id, qid)})
    b.sync()
    for _ in range(4):  # every open question (of every run) voiced and posted
        b.flush(), neon_chat.work(repo.root, conn)
    b.flush()
    ts = questions._q(conn, run_id, qid)["slack_ts"]
    assert ts is not None
    return run_id, conn, qid, b, ts


def intent(run_id, qid, reply="알겠습니다.", **kw):
    return {"output": {"reply": reply, "intent": {"run_id": run_id, "question_id": qid, "confident": True, **kw}}}


def second_parked_run(repo):
    """Another parked run in the same project (its own open checkpoint question)."""
    run_id, conn = single(repo, {**SCENARIO, "unused#9": {}}, budget=TIGHT, topic="other")  # a new config commit
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision", out
    return run_id, out["outcome"]["question_id"]


def test_f02_a_thread_reply_never_decides_another_runs_question(repo):
    other, other_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(other, other_q, choice="A")})
    b.receive(thread_reply("E1", "응 그렇게 해", ts))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, other, other_q)["state"] == "open"
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert not conn.execute("SELECT 1 FROM slack_outbox WHERE kind='proposal'").fetchone()   # nothing offered (N70)


def test_f03_a_decision_with_options_is_never_answered_with_free_text(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice=None, answer="알아서 해줘")})
    b.receive(thread_reply("E1", "알아서 해줘", ts))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert not conn.execute("SELECT 1 FROM question_answers WHERE outcome='applied'").fetchone()


def test_f04_the_decision_and_the_turns_end_commit_together(repo, monkeypatch):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "한 번 더 해", ts))
    b.process()
    real, boom = slack_bridge.enqueue, []

    def enqueue_once_failing(*a, **kw):  # the process dies while recording the reply
        if not boom:
            boom.append(1)
            raise RuntimeError("crash")
        return real(*a, **kw)
    monkeypatch.setattr(slack_bridge, "enqueue", enqueue_once_failing)
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"        # nothing half-applied
    assert not conn.execute("SELECT 1 FROM question_answers WHERE outcome='applied'").fetchone()


def test_f05_a_hold_given_after_the_message_wins_over_neons_later_reading(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 해보자", ts))
    b.process()                                                     # Neon has not read it yet
    held = questions.apply_answer(repo.root, conn, run_id, qid, {"hold": True}, source="terminal",
                                  answer_key="terminal:hold", evidence={})
    assert held["outcome"] == "held"
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "held"
    assert not conn.execute("SELECT 1 FROM question_answers WHERE source='slack' AND outcome='applied'").fetchone()


def test_f06_a_reply_to_an_older_option_set_is_stale(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "첫 번째로 할게", ts))
    b.process()
    with store.tx(conn):  # the options moved on after the message the person replied to
        conn.execute("UPDATE questions SET option_version=option_version+1 WHERE run_id=? AND question_id=?",
                     (run_id, qid))
    neon_chat.work(repo.root, conn), b.flush()
    assert not b.t.messages[-1].get("buttons")                  # no confirm button on a set that moved on
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_f07_a_hold_through_neon_is_confirmed_not_refused(repo):
    from test_neon_chat import confirm
    reply = "보류하시는 걸로 이해했어요."
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, reply, choice="B")})
    b.receive(thread_reply("E1", "일단 보류하자", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert confirm(b)["outcome"] == "held"
    assert questions._q(conn, run_id, qid)["state"] == "held"


def test_f08_a_chat_carries_one_runs_records_only(repo):
    other, other_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface": {"output": {"reply": "확인했어요.", "intent": None}}})
    b.receive(top("E5", "지금 어떻게 돼가?"))
    b.process(), neon_chat.work(repo.root, conn)
    [row] = conn.execute("SELECT run_id, result FROM invocations WHERE method='slack_chat'").fetchall()
    packet = json.dumps(json.loads(row["result"])["extra"]["packet"], ensure_ascii=False)
    seen = {other, run_id} - ({row["run_id"]})
    assert not any(r in packet for r in seen), "another run's records went into the call"


def test_f09_a_spent_work_budget_does_not_silence_neon(repo, monkeypatch):
    run_id, conn, out = parked(repo)
    said = "결정이 필요해요. 한 번 더 할까요?"
    b = talk(repo, conn, {"slack_voice:human_interface#1": {"output": {"text": said}}})
    monkeypatch.setattr(reviews, "real_cap", lambda conn, root, run_id: 0)   # every work call spent
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[0]["text"] == said


def test_f10_the_report_loop_holds_no_read_cursor_while_ticks_write(repo, monkeypatch):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro import reporting
    from test_slack_real_transport import FakeSocket, FakeWeb
    run_id, conn, out = parked(repo)
    repo.flow("new", "--topic", "second")                            # two runs: the loop iterates
    talk(repo, conn)
    other = store.connect(repo.root / ".maestro")

    def tick(root, c, rid):  # the Neon worker commits a real change between two ticks
        other.execute("INSERT INTO slack_voice VALUES (?, 'pending', NULL, NULL, 0, 'x')", (f"probe:{rid}",))
        with store.tx(c):
            c.execute("UPDATE runs SET updated_at=? WHERE run_id=?", (store.now() + "~", rid))
    monkeypatch.setattr(reporting, "tick", tick)
    assert slack_bridge.serve(repo.root, conn, FakeWeb(), FakeSocket(conn), SocketModeResponse, once=True,
                              emit=lambda **kv: None, pilot=False) in (0, 1)


def test_f11_a_stopping_worker_starts_no_further_call(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface": {"output": {"reply": "네.", "intent": None}}})
    for i in range(3):
        b.receive(top(f"E{i}", f"질문 {i}"))
    b.process()
    calls = []
    out = neon_chat.work(repo.root, conn, stop=lambda: calls.append(1) or len(calls) > 1)
    assert out["chats"] == 1
    assert conn.execute("SELECT COUNT(*) FROM slack_turns WHERE state='pending'").fetchone()[0] == 2


def test_f12_shortened_numbers_glued_ids_and_hex_run_ids_are_caught():
    src = json.dumps({"n": 12345678, "q": "Q-1", "sha": "3b2fbbfc35566c0e456798c34903b7609a3d30ca"})
    assert neon_chat.problems("값은 1234567입니다", src) == ["not in the inputs: '1234567'"]
    assert neon_chat.problems("질문Q-1에 답해 주세요", src) == ["internal id: 'Q-1'"]
    assert neon_chat.problems("r-abcdefabcdef 작업", src) == ["internal id: 'r-abcdefabcdef'"]
    assert neon_chat.problems("커밋 3b2fbbf", src) == []
