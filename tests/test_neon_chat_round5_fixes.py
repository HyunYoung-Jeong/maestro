"""Regression tests for the fourth Codex re-review of ADR-0020 (2026-12-22): each fails on 9b188c6."""

import json
import threading
import time

import pytest

from maestro import neon_chat, questions, store
from maestro.slack_bridge import enqueue

from test_acceptance_hitl import thread_reply
from test_neon_chat import top
from test_neon_chat_review_fixes import intent, posted_question, second_parked_run


def _scenario(repo, **steps):
    sc = repo.root / "orchestration" / "scenario.json"
    sc.write_text(json.dumps({**json.loads(sc.read_text()), **steps}))


def test_n33_a_top_level_message_older_than_the_decision_post_decides_nothing(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(top("E1", "마지막 선택지로 해", ts="1.000000"))   # written before that post reached Slack
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n34_with_several_decisions_shown_a_message_outside_their_threads_decides_nothing(repo):
    older, older_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    _scenario(repo, **{"slack_chat:human_interface#1": intent(older, older_q, "진행할게요.", choice="A")})
    with store.tx(conn):                                        # a run-less list post, replied to
        enqueue(conn, "list:x", None, None, "list", "기다리는 결정 두 개")
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts='5000.000001' WHERE item_key='list:x'")
    b.receive(thread_reply("E1", "첫 번째 거 진행해", "5000.000001"))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, older, older_q)["state"] == "open"
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert b.t.messages[-1]["text"] == neon_chat.SEVERAL


def test_n31_a_run_decision_made_in_the_terminal_meanwhile_makes_the_reading_stale(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "한 번 더 해", ts))
    b.process()
    with store.tx(conn):  # `flow decide` for the run (no question), recorded while Neon was reading
        store.append_event(conn, run_id, "run_decision_recorded", {"path": "decisions/run.json", "sha256": "x",
                                                                   "question": None, "extra_review_rounds": 1})
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n32_an_unreadable_later_correction_stops_the_earlier_answer(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "진행할게요.", choice="A"),
        "slack_chat:human_interface#2": {"failure": "timeout"},
        "slack_chat:human_interface#3": {"failure": "timeout"}})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    b.receive(thread_reply("E2", "아니, 일단 기다려", ts))
    b.process()
    for _ in range(3):
        neon_chat.work(repo.root, conn)
    b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert neon_chat.UNREAD_LATER in [m["text"] for m in b.t.messages]


def test_n29_uppercase_and_labelled_digit_free_shas_are_checked():
    src = json.dumps({"sha": "0123456789abcdef0123456789abcdef01234567"})
    assert neon_chat.problems("커밋은 DEADBEEF예요", src) == ["not in the inputs: 'deadbeef'"]
    assert neon_chat.problems("SHA:deadbeef 입니다", src) == ["not in the inputs: 'deadbeef'"]
    assert neon_chat.problems("커밋 0123456", src) == []


def test_n10_the_ack_lands_while_the_fake_model_is_sleeping(repo, monkeypatch):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.adapters import fake
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_neon_chat import talk
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface#1": {"delay": 2.0, "output": {"text": "결정이 필요해요."}}})
    sleeping, span, real_sleep = threading.Event(), {}, time.sleep

    class Clock:  # the fake adapter's own sleep: the model is running exactly while it lasts
        @staticmethod
        def sleep(s):
            if threading.current_thread().name.startswith("neon") and "start" not in span:
                span["start"] = time.monotonic()
                sleeping.set()
                real_sleep(s)
                span["end"] = time.monotonic()
            else:
                real_sleep(s)
    monkeypatch.setattr(fake, "time", Clock)

    class LateSocket(FakeSocket):
        def connect(self):
            def later():
                sleeping.wait(10)
                for listener in self.socket_mode_request_listeners:
                    listener(self, SocketModeRequest.from_dict(dm_envelope("Ev2", "안녕")))
            threading.Thread(target=later, daemon=True).start()

        def send_socket_mode_response(self, resp):
            span.setdefault("ack", time.monotonic())
            super().send_socket_mode_response(resp)
    assert serve(repo.root, conn, FakeWeb(), LateSocket(conn), SocketModeResponse, seconds=5, emit=lambda **kv: None,
                 pilot=False) == 0
    assert span["start"] < span["ack"] < span["end"], span     # ACKed while the model call was running
