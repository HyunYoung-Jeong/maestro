"""Regression tests for the third Codex re-review of ADR-0020 (2026-12-22): each fails on fd27082."""

import json
import threading
import time

import pytest

from maestro import neon_chat, questions, specialists, store
from maestro.slack_bridge import enqueue

from test_acceptance_hitl import thread_reply
from test_neon_chat import top
from test_neon_chat_review_fixes import intent, posted_question


def _work(b, repo, conn):
    b.process(), neon_chat.work(repo.root, conn), b.flush()


def _scenario(repo, **steps):
    sc = repo.root / "orchestration" / "scenario.json"
    sc.write_text(json.dumps({**json.loads(sc.read_text()), **steps}))


def test_n25_a_number_neon_makes_up_is_never_recorded_as_the_decision(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "그렇게 할게요.", answer="900초로 한다")})
    with store.tx(conn):
        conn.execute("UPDATE questions SET options='[]' WHERE run_id=? AND question_id=?", (run_id, qid))
    b.receive(top("E1", "그 결정은 30초로 해 줘"))
    _work(b, repo, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"
    post = next(m for m in b.t.messages if m["key"].startswith("proposal:"))   # Neon never writes a decision itself:
    assert "그 결정은 30초로 해 줘" in post["text"] and "900" not in post["text"]  # the person's words are offered


def test_n23_an_unrelated_unknown_post_does_not_block_a_reply_under_a_known_one(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": {"output": {"reply": "보고 내용은 이래요.", "intent": None}}})
    with store.tx(conn):
        enqueue(conn, "report:x", run_id, None, "report", "보고")
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts='555.000001' WHERE item_key='report:x'")
        enqueue(conn, "other:y", None, None, "status", "다른 것")
        conn.execute("UPDATE slack_outbox SET state='unknown', unknown_at=? WHERE item_key='other:y'", (time.time(),))
    b.receive(thread_reply("E1", "이 보고 무슨 뜻이야?", "555.000001"))
    b.process()
    assert conn.execute("SELECT state FROM slack_inbox WHERE dedup_key LIKE '%E1%'").fetchone()[0] == "done"


def test_n23_a_reply_under_an_unplaceable_post_stops_waiting(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    with store.tx(conn):
        enqueue(conn, "other:y", None, None, "status", "다른 것")
        conn.execute("UPDATE slack_outbox SET state='unknown', unknown_at=? WHERE item_key='other:y'", (time.time(),))
    b.receive(thread_reply("E1", "응", "999.000001"))
    with store.tx(conn):
        conn.execute("UPDATE slack_inbox SET created_at='2000-01-01T00:00:00+00:00'")
    b.process()
    assert conn.execute("SELECT state FROM slack_inbox").fetchone()[0] == "done"


def test_n22_a_reply_under_a_post_that_cannot_be_placed_decides_nothing(repo):
    from test_neon_chat_review_fixes import second_parked_run
    older, older_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    _scenario(repo, **{"slack_chat:human_interface#1": intent(run_id, qid, choice="A")})
    b.receive(thread_reply("E1", "그래 진행해", "999.000001"))   # the lost post of a cancelled question
    _work(b, repo, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert questions._q(conn, older, older_q)["state"] == "open"
    assert b.t.messages[-1]["text"].startswith("어느 메시지에 대한 답인지")


def test_n24_a_top_level_answer_uses_the_option_set_last_shown(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    with store.tx(conn):  # options changed; the new post is still waiting for Neon's voice
        conn.execute("UPDATE questions SET option_version=option_version+1 WHERE run_id=? AND question_id=?",
                     (run_id, qid))
    b.receive(top("E1", "첫 번째로 해"))
    b.process(), neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"
    shown = conn.execute("SELECT option_version FROM slack_outbox WHERE kind='question'").fetchone()[0]
    assert conn.execute("SELECT option_version FROM slack_outbox WHERE kind='proposal'").fetchone()[0] == shown  # N69


def test_n27_turning_voice_off_answers_what_an_earlier_serve_left(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_slack_real_transport import FakeSocket, FakeWeb
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    b.receive(top("E1", "지금 뭐해?"))
    b.process()                                                 # a turn left pending
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('voice = "human_interface"', ""))
    serve(repo.root, conn, FakeWeb(), FakeSocket(conn), SocketModeResponse, once=True, emit=lambda **kv: None,
          pilot=False)
    assert conn.execute("SELECT state FROM slack_turns").fetchone()[0] == "done"
    assert conn.execute("SELECT COUNT(*) FROM slack_voice WHERE state='pending'").fetchone()[0] == 0


def test_n28_neon_answers_in_the_thread_the_person_wrote_in(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": {"output": {"reply": "그건 이런 뜻이에요.", "intent": None}}})
    b.receive(thread_reply("E1", "이게 무슨 뜻이야?", ts))
    b.process()
    with store.tx(conn):  # the question is posted again (new options) before Neon answers
        conn.execute("UPDATE questions SET slack_ts='888.000001' WHERE run_id=? AND question_id=?", (run_id, qid))
    neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[-1]["thread_ts"] == ts


def test_n29_a_number_built_from_two_inputs_or_a_bare_hex_word_is_not_a_fact():
    src = json.dumps({"a": 1, "b": 500, "sha": "0123456789abcdef0123456789abcdef01234567"})
    assert neon_chat.problems("1,500회 돌렸어요", src) == ["not in the inputs: '1,500'"]
    assert neon_chat.problems("커밋은 deadbeef예요", src) == ["not in the inputs: 'deadbeef'"]
    assert neon_chat.problems("커밋은 0123456이에요, 1과 500", src) == []


def test_f11_stopping_during_the_fallback_reservation_starts_nothing(repo, monkeypatch):
    from maestro import reviews
    from test_p8_specialists import play, setup_run
    monkeypatch.setattr(reviews, "preapproved_fallbacks", lambda root: ["operations_assistant"])
    run_id, conn = setup_run(repo, {})
    play(repo, operations_assistant__1={"failure": "timeout"}, operations_assistant__2={"output": {"text": "x"}})
    checks = []                                                   # running until the fallback is reserved
    res, attempts = specialists.call(repo.root, conn, store.get_run(conn, run_id), "operations_assistant", "ops",
                                     "S-stop", {"a.json": "{}"}, specialists.DRAFT_SCHEMA, "p",
                                     stop=lambda: checks.append(1) or len(checks) > 1)
    assert attempts[-1]["refused"] == "stopping"
    assert conn.execute("SELECT COUNT(*) FROM invocations").fetchone()[0] == 1


def test_n10_the_ack_lands_while_the_model_is_running(repo, monkeypatch):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse

    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_neon_chat import talk
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface#1": {"delay": 2.0, "output": {"text": "결정이 필요해요."}}})
    running, span = threading.Event(), {}
    real = specialists._invoke

    def timed(*a, **kw):  # past the packet and the reservation: the model itself is now running
        first = "start" not in span
        if first:
            span["start"] = time.monotonic()
            running.set()
        try:
            return real(*a, **kw)
        finally:
            if first:
                span["end"] = time.monotonic()
    monkeypatch.setattr(specialists, "_invoke", timed)

    class LateSocket(FakeSocket):
        def connect(self):
            def later():
                running.wait(10)
                time.sleep(0.3)
                for listener in self.socket_mode_request_listeners:
                    listener(self, SocketModeRequest.from_dict(dm_envelope("Ev2", "안녕")))
            threading.Thread(target=later, daemon=True).start()

        def send_socket_mode_response(self, resp):
            span.setdefault("ack", time.monotonic())
            super().send_socket_mode_response(resp)
    assert serve(repo.root, conn, FakeWeb(), LateSocket(conn), SocketModeResponse, seconds=5, emit=lambda **kv: None,
                 pilot=False) == 0
    assert span["start"] + 0.3 <= span["ack"] < span["end"] - 0.5, span   # well inside the 2 s model call
