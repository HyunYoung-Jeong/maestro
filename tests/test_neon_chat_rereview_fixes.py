"""Regression tests for the Codex re-review of ADR-0020 (2026-12-21): each fails on 314dca8."""

import json
import threading
import time

import pytest

from maestro import MaestroError, neon_chat, questions, store

from test_neon_chat import talk, top
from test_neon_chat_review_fixes import VOICE, intent, posted_question, second_parked_run
from test_acceptance_hitl import thread_reply
from test_slack_bridge import button


def test_n01_options_added_while_neon_reads_make_a_free_text_answer_stale(repo, monkeypatch):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, answer="오류를 낸다")})
    with store.tx(conn):  # a decision without options (free text)
        conn.execute("UPDATE questions SET options='[]' WHERE run_id=? AND question_id=?", (run_id, qid))
    real = neon_chat._ask

    def ask_then_classified(*a, **kw):  # the classifier adds options while Neon is reading
        out = real(*a, **kw)
        with store.tx(conn):
            conn.execute("UPDATE questions SET options=?, option_version=option_version+1 WHERE run_id=? AND"
                         " question_id=?", (json.dumps([{"id": "A", "label": "오류"}, {"id": "B", "label": "0"}]),
                                            run_id, qid))
        return out
    monkeypatch.setattr(neon_chat, "_ask", ask_then_classified)
    b.receive(top("E1", "빈 리스트면 에러 내는 걸로 해"))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"


def _sent_item(conn, run_id, ts):
    from maestro.slack_bridge import enqueue
    with store.tx(conn):
        enqueue(conn, f"report:{run_id}:x", run_id, None, "report", "보고")
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts=? WHERE item_key=?", (ts, f"report:{run_id}:x"))


def test_n02_a_reply_under_any_message_of_a_run_is_about_that_run(repo):
    older, older_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    _sent_item(conn, older, "777.000001")                     # a report of the other run, replied to
    b.receive(thread_reply("E1", "응 그렇게 해", "777.000001"))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert conn.execute("SELECT run_id FROM slack_turns").fetchone()[0] == older


def test_n03_a_top_level_message_keeps_the_run_it_arrived_for(repo):
    older, older_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    sc = repo.root / "orchestration" / "scenario.json"
    sc.write_text(json.dumps({**json.loads(sc.read_text()), "slack_chat:human_interface#1": intent(older, older_q,
                                                                                                     choice="A")}))
    b.receive(top("E1", "그래 그렇게 해"))
    b.process()                                                # arrives while both runs ask: the newest
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t1",
                           evidence={})                        # then settled in the terminal; only `older` asks
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, older, older_q)["state"] == "open"   # never moved to the run that asks now


def test_n04_two_workers_never_take_the_same_message(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface": {"delay": 0.5, **intent(r, q, choice="A")}})
    b.receive(thread_reply("E1", "그래 해보자", ts))
    b.process()
    key = conn.execute("SELECT turn_key FROM slack_turns").fetchone()[0]
    errors = []

    def worker():
        c = store.connect(repo.root / ".maestro")
        try:
            neon_chat.chat(repo.root, c, key)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE method='slack_chat'").fetchone()[0] == 1, errors


def test_n05_a_hold_received_but_not_yet_processed_wins(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 해보자", ts))
    b.process()
    ov = questions._q(conn, run_id, qid)["option_version"]
    b.receive(button(run_id, qid, "B", ts, ov=ov))             # a hold click, persisted, not processed yet
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"  # nothing decided before that click
    b.process()                                                # the hold
    neon_chat.work(repo.root, conn)                            # Neon's kept reading: now stale
    assert questions._q(conn, run_id, qid)["state"] == "held"
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE method='slack_chat'").fetchone()[0] == 1


def test_n05_an_earlier_hold_in_the_same_second_does_not_block_a_newer_answer(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    questions.apply_answer(repo.root, conn, run_id, qid, {"hold": True}, source="terminal", answer_key="t-hold",
                           evidence={})
    b.receive(thread_reply("E1", "아니다, 한 번 더 해", ts))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "answered"


def test_n06_a_confident_reading_the_runtime_cannot_apply_never_claims_success(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "좋아요, 그렇게 진행할게요!", choice=None, answer="알아서")})
    b.receive(thread_reply("E1", "알아서 해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[-1]["text"] == neon_chat.NOT_APPLIED


def test_n07_trouble_after_the_commit_never_adds_a_refusal(repo, monkeypatch):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "한 번 더 진행할게요.", choice="A")})
    b.receive(thread_reply("E1", "한 번 더", ts))
    b.process()

    def boom(*a, **kw):
        raise MaestroError("artifact changed", code="artifact_changed")
    monkeypatch.setattr(questions, "consume_resumes", boom)
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "answered"
    kinds = [r[0] for r in conn.execute("SELECT kind FROM slack_outbox WHERE question_id=?", (qid,))]
    assert "stale" not in kinds and "chat" in kinds


def test_n08_markup_and_signs_do_not_slip_past_the_checks():
    src = json.dumps({"q": "Q-1", "n": 3})
    assert neon_chat.problems("_Q-1_ 질문이에요", src) == ["internal id: 'Q-1'"]
    assert neon_chat.problems("*Q-1* 질문", src) == ["internal id: 'Q-1'"]
    assert neon_chat.problems("값은 -3이에요", src) == ["not in the inputs: '-3'"]
    assert neon_chat.problems("값은 .3이에요", src) == ["not in the inputs: '.3'"]
    assert neon_chat.problems("값은 3이에요", src) == []


def test_n10_serve_acks_an_event_that_arrives_during_a_neon_call(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface#1": {"delay": 2.5, "output": {"text": "결정이 필요해요."}}})
    voiced = []

    class LateSocket(FakeSocket):
        def connect(self):
            def later():
                time.sleep(0.8)                                 # the Neon call (2.5 s) is under way
                for listener in self.socket_mode_request_listeners:
                    listener(self, SocketModeRequest.from_dict(dm_envelope("Ev2", "안녕")))
            threading.Thread(target=later, daemon=True).start()

        def send_socket_mode_response(self, resp):
            self.acked_at = time.monotonic()
            super().send_socket_mode_response(resp)

    class Web(FakeWeb):
        def chat_postMessage(self, **kw):
            voiced.append(time.monotonic())
            return super().chat_postMessage(**kw)
    sock, web = LateSocket(conn), Web()
    assert serve(repo.root, conn, web, sock, SocketModeResponse, seconds=5, emit=lambda **kv: None, pilot=False) == 0
    assert voiced and sock.acked_at < voiced[0], "the ACK waited for the Neon call"


def test_f11_a_stopping_worker_makes_no_retry_and_once_counts_its_replies(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface#1": {"output": {"text": "T-1 결정"}},       # rejected: an id
                      "slack_voice:human_interface#2": {"output": {"text": "결정이 필요해요."}}})
    b = __import__("maestro.slack_bridge", fromlist=["Bridge"]).Bridge(repo.root, conn,
                                                                        __import__("maestro.slack_bridge", fromlist=[
                                                                            "FakeTransport"]).FakeTransport())
    b.sync(), b.flush()
    checks = []
    neon_chat.work(repo.root, conn, stop=lambda: checks.append(1) or len(checks) > 1)
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE method='slack_voice'").fetchone()[0] == 1
    sc = repo.root / "orchestration" / "scenario.json"
    sc.write_text(json.dumps({**json.loads(sc.read_text()), "slack_chat:human_interface": {
        "delay": 0.5, "output": {"reply": "안녕하세요.", "intent": None}}}))
    rc = serve(repo.root, conn, FakeWeb(), FakeSocket(conn, [dm_envelope("Ev3", "안녕")]), SocketModeResponse,
               once=True, emit=lambda **kv: None, pilot=False)
    assert rc == 1                                              # the reply queued while stopping is still owed
