"""Regression tests for the second Codex re-review of ADR-0020 (2026-12-21): each fails on a876e67."""

import fcntl
import json
import threading
import time

import pytest

from maestro import MaestroError, neon_chat, questions, specialists, store
from maestro.slack_bridge import Bridge

from test_acceptance_hitl import thread_reply
from test_neon_chat import top
from test_neon_chat_review_fixes import intent, posted_question, second_parked_run


def _work(b, repo, conn):
    b.process(), neon_chat.work(repo.root, conn)


def test_one_serve_per_project(repo):  # N04, N14, N17: no second process ever handles the same messages
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_slack_real_transport import FakeSocket, FakeWeb
    run_id, conn, out = parked(repo)
    with open(repo.root / ".maestro" / "slack-serve.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a serve already running
        with pytest.raises(MaestroError) as e:
            serve(repo.root, conn, FakeWeb(), FakeSocket(conn), SocketModeResponse, once=True,
                  emit=lambda **kv: None, pilot=False)
    assert e.value.code == "slack_serve_running"


def test_f05_a_terminal_hold_between_receipt_and_processing_wins(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    questions.apply_answer(repo.root, conn, run_id, qid, {"hold": True}, source="terminal", answer_key="t-hold",
                           evidence={})                      # after the message arrived, before it was handled
    _work(b, repo, conn)
    assert questions._q(conn, run_id, qid)["state"] == "held"


def test_n03_the_run_is_the_one_asking_when_the_message_arrives(repo):
    older, older_q = second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t0",
                           evidence={})                      # only `older` asks when the message arrives
    b.receive(top("E1", "그래 그렇게 해"))
    questions.apply_answer(repo.root, conn, older, older_q, {"choice": "A"}, source="terminal", answer_key="t1",
                           evidence={})                      # settled before it is handled: none asks then
    b.process()
    assert conn.execute("SELECT run_id FROM slack_turns").fetchone()[0] == older


def test_n11_n12_only_decisions_open_at_receipt_with_the_options_then_shown(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(top("E1", "그래 그렇게 해"))
    with store.tx(conn):                                     # the option set moves on before Neon reads it
        conn.execute("UPDATE questions SET option_version=option_version+1 WHERE run_id=? AND question_id=?",
                     (run_id, qid))
    _work(b, repo, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n12_a_decision_opened_after_the_message_is_not_decided_by_it(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    b.receive(top("E1", "그래 그렇게 해"))
    with store.tx(conn):                                     # as if it opened after the message arrived
        conn.execute("UPDATE slack_inbox SET context=json_set(context, '$.shown', json('[]'))")
    sc = repo.root / "orchestration" / "scenario.json"
    sc.write_text(json.dumps({**json.loads(sc.read_text()),
                              "slack_chat:human_interface#1": intent(run_id, qid, choice="A")}))
    _work(b, repo, conn)
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n13_a_direct_free_text_answer_carries_the_posted_option_version(repo, monkeypatch):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    with store.tx(conn):
        conn.execute("UPDATE questions SET options='[]' WHERE run_id=? AND question_id=?", (run_id, qid))
    real = Bridge._apply

    def classified_first(self, q, answer, key, evidence):  # options added just before the apply
        with store.tx(self.conn):
            self.conn.execute("UPDATE questions SET options=?, option_version=option_version+1 WHERE run_id=? AND"
                              " question_id=?", (json.dumps([{"id": "A", "label": "x"}, {"id": "B", "label": "y"}]),
                                                 run_id, qid))
        return real(self, q, answer, key, evidence)
    monkeypatch.setattr(Bridge, "_apply", classified_first)
    b.voice = False
    b.receive(thread_reply("E1", "빈 리스트면 오류", ts))
    b.process()
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n15_a_later_conversational_instruction_wins_over_an_earlier_one(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "보류할게요.", choice="B"),
        "slack_chat:human_interface#2": intent(r, q, "진행할게요.", choice="A")})
    b.receive(thread_reply("E1", "일단 멈춰", ts))
    b.receive(thread_reply("E2", "아니다, 한 번 더 해", ts))
    b.process()
    for _ in range(3):
        neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "answered"


def test_n16_an_old_unhandled_event_does_not_block_a_decision_forever(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    b.process()
    with store.tx(conn):                                     # a later event stuck on a post never resolved
        conn.execute("INSERT INTO slack_inbox (dedup_key, payload, state, context, created_at) VALUES"
                     " ('stuck', '{}', 'received', ?, ?)", (json.dumps({"at": time.time() - 3600}), store.now()))
    neon_chat.work(repo.root, conn)
    assert questions._q(conn, run_id, qid)["state"] == "answered"


def test_n18_once_counts_a_message_received_but_not_handled(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    from test_neon_chat import talk
    run_id, conn, out = parked(repo)
    talk(repo, conn)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('voice = "human_interface"', ""))  # plain runtime texts
    sock = FakeSocket(conn)
    from maestro.slack_bridge import enqueue
    with store.tx(conn):                                     # two ready posts: `between` runs after the first
        enqueue(conn, "status:a", None, None, "status", "하나")
        enqueue(conn, "status:b", None, None, "status", "둘")

    class Web(FakeWeb):
        def chat_postMessage(self, **kw):  # a DM arrives while flush posts: ACKed by `between`, not processed
            for listener in sock.socket_mode_request_listeners:
                listener(sock, SocketModeRequest.from_dict(dm_envelope(f"Ev{len(self.calls)}", "안녕")))
            return super().chat_postMessage(**kw)
    assert serve(repo.root, conn, Web(), sock, SocketModeResponse, once=True, emit=lambda **kv: None,
                 pilot=False) == 1


def test_n19_unicode_minus_and_signed_decimals_are_numbers_of_their_own():
    src = json.dumps({"n": 3, "m": ".3"})
    assert neon_chat.problems("값은 \u22123이에요", src) == ["not in the inputs: '-3'"]
    assert neon_chat.problems("값은 -.3이에요", src) == ["not in the inputs: '-.3'"]
    assert neon_chat.problems("값은 3, .3이에요", src) == []


def test_f11_a_stopping_caller_starts_no_fallback(repo, monkeypatch):
    from maestro import reviews
    from test_p8_specialists import play, setup_run
    monkeypatch.setattr(reviews, "preapproved_fallbacks", lambda root: ["operations_assistant"])
    run_id, conn = setup_run(repo, {})
    play(repo, operations_assistant__1={"failure": "timeout"}, operations_assistant__2={"output": {"text": "x"}})
    res, attempts = specialists.call(repo.root, conn, store.get_run(conn, run_id), "operations_assistant", "ops",
                                     "S-stop", {"a.json": "{}"}, specialists.DRAFT_SCHEMA, "p", stop=lambda: True)
    assert attempts[-1]["refused"] == "stopping"
    assert conn.execute("SELECT COUNT(*) FROM invocations").fetchone()[0] == 1


def test_n10_serve_acks_an_event_that_arrives_while_neon_is_writing(repo, monkeypatch):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_neon_chat import talk
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface#1": {"delay": 2.0, "output": {"text": "결정이 필요해요."}}})
    calling, span = threading.Event(), {}
    real = neon_chat.voice

    def timed(*a, **kw):
        span["start"] = time.monotonic()
        calling.set()
        try:
            return real(*a, **kw)
        finally:
            span["end"] = time.monotonic()
    monkeypatch.setattr(neon_chat, "voice", timed)

    class LateSocket(FakeSocket):
        def connect(self):
            def later():
                calling.wait(10)                            # only once the Neon call is under way
                for listener in self.socket_mode_request_listeners:
                    listener(self, SocketModeRequest.from_dict(dm_envelope("Ev2", "안녕")))
            threading.Thread(target=later, daemon=True).start()

        def send_socket_mode_response(self, resp):
            span["ack"] = time.monotonic()
            super().send_socket_mode_response(resp)
    assert serve(repo.root, conn, FakeWeb(), LateSocket(conn), SocketModeResponse, seconds=5, emit=lambda **kv: None,
                 pilot=False) == 0
    assert span["start"] < span["ack"] < span["end"], span   # ACKed during the call, not after it
