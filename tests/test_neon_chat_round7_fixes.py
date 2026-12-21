"""Regression tests for the sixth Codex re-review of ADR-0020 (confirm-button path): each fails on 14b251f."""

import json
import time

import pytest

from maestro import neon_chat, questions, store
from maestro.slack_bridge import enqueue

from test_neon_chat import confirm, top
from test_neon_chat_review_fixes import intent, posted_question, second_parked_run


def reply(eid, text, thread):
    """A thread reply with a real (numeric, current) Slack ts."""
    return {"type": "event_callback", "event_id": eid, "team_id": "T0",
            "event": {"type": "message", "channel": "D0", "user": "U0", "text": text, "ts": f"{time.time():.6f}",
                      "thread_ts": thread}}


def _proposed(repo, choice="A", text="그래 진행해", **extra):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "그렇게 이해했어요.", choice=choice), **extra})
    b.receive(reply("E1", text, ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    return run_id, conn, qid, b, ts


def test_n51_a_click_on_a_proposal_whose_post_is_not_known_yet_waits(repo):
    run_id, conn, qid, b, ts = _proposed(repo)
    post = b.t.messages[-1]
    with store.tx(conn):
        conn.execute("UPDATE slack_outbox SET state='unknown', slack_ts=NULL WHERE kind='proposal'")
    btn = post["buttons"][0]
    b.receive({"type": "block_actions", "team": {"id": "T0"}, "user": {"id": "U0"}, "channel": {"id": "D0"},
               "message": {"ts": post["ts"]}, "actions": [{"action_id": "choose:A", "value": btn["value"],
                                                           "action_ts": "1.1"}]})
    b.process()
    assert conn.execute("SELECT state FROM slack_inbox WHERE dedup_key LIKE 'action:%'").fetchone()[0] == "received"
    with store.tx(conn):
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts=? WHERE kind='proposal'", (post["ts"],))
    assert b.process()[-1]["outcome"] == "applied"


def test_n52_two_options_with_one_label_say_what_they_do(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "보류로 이해했어요.", choice="A")})
    with store.tx(conn):
        conn.execute("UPDATE questions SET options=? WHERE run_id=? AND question_id=?",
                     (json.dumps([{"id": "A", "label": "이 작업 보류"},
                                  {"id": "B", "label": "이 작업 보류", "hold": True}]), run_id, qid))
    b.receive(reply("E1", "보류해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert "선택: 이 작업 보류 → 답변으로 기록하고 진행" in b.t.messages[-1]["text"]


def test_n53_slack_s_cut_never_hides_the_option_the_button_confirms(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "가" * 2500, choice="A")})
    with store.tx(conn):
        conn.execute("UPDATE questions SET text=? WHERE run_id=? AND question_id=?", ("나" * 4000, run_id, qid))
    b.receive(reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    text = b.t.messages[-1]["text"]
    assert len(text) <= 3000 and text.startswith("선택: ")


def test_n54_several_open_decisions_do_not_silence_a_plain_answer(repo):
    second_parked_run(repo)
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": {"output": {"reply": "그 보고서는 이런 뜻이에요.", "intent": None}}})
    b.receive(top("E1", "이 보고서 무슨 뜻이야?"))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[-1]["text"] == "그 보고서는 이런 뜻이에요."


def test_n55_a_proposal_that_expired_before_posting_says_so(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn)
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    b.flush()
    post = next(m for m in reversed(b.t.messages) if m["key"].startswith("proposal:"))
    assert not post.get("buttons") and neon_chat.EXPIRED in post["text"] and neon_chat.CONFIRM_HINT not in post["text"]


def test_n56_a_follow_up_in_a_report_thread_stays_with_its_proposal(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A"),
        "slack_chat:human_interface#2": {"output": {"reply": "네.", "intent": None}}})
    with store.tx(conn):
        enqueue(conn, "report:x", run_id, None, "report", "보고")
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts='777.000001' WHERE item_key='report:x'")
    b.receive(reply("E1", "그래 진행해", "777.000001"))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[-1]["thread_ts"] == "777.000001" and b.t.messages[-1]["key"].startswith("proposal:")
    b.receive(reply("E2", "잠깐, 그거 맞아?", "777.000001"))
    b.process()
    assert conn.execute("SELECT question_id FROM slack_turns WHERE turn_key LIKE '%E2%'").fetchone()[0] == qid


def test_n57_a_click_after_another_choice_was_made_hears_back(repo):
    run_id, conn, qid, b, ts = _proposed(repo, choice="B", text="보류해")
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    confirm(b)
    assert conn.execute("SELECT 1 FROM slack_outbox WHERE item_key LIKE '%:stale:action:%'").fetchone()


def test_n58_once_with_voice_finishes_its_pass(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_acceptance_hitl import parked
    from test_neon_chat import talk
    from test_slack_real_transport import FakeSocket, FakeWeb
    run_id, conn, out = parked(repo)
    talk(repo, conn, {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요."}}})
    assert serve(repo.root, conn, FakeWeb(), FakeSocket(conn), SocketModeResponse, once=True,
                 emit=lambda **kv: None, pilot=False) == 0
    assert conn.execute("SELECT COUNT(*) FROM slack_outbox WHERE state != 'sent'").fetchone()[0] == 0


def test_n59_relative_paths_and_bare_web_addresses_are_refused():
    assert neon_chat.problems("자세한 건 ../private/notes.md 를 보세요", "{}")[0].startswith("link or local path")
    assert neon_chat.problems("www.example.com 에서 확인하세요", "{}")[0].startswith("link or local path")


def test_n48_ids_named_in_the_inputs_are_internal_whatever_their_shape():
    files = {"a.json": json.dumps({"findings": [{"finding_id": "BUG123"}, {"finding_id": "f01"}],
                                   "task_names": {"T1": "계산기"}})}
    ids = neon_chat._ids(files)
    assert ids == {"bug123", "f01", "t1"}
    assert neon_chat.problems("BUG123와 f01을 고쳤어요", files["a.json"], ids) == [
        "internal id: 'BUG123'", "internal id: 'f01'"]


def test_n50_turning_voice_off_answers_an_unhandled_message_once(repo):
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_slack_real_transport import FakeSocket, FakeWeb
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {})
    b.receive(top("E1", "지금 뭐해?"))
    key = conn.execute("SELECT dedup_key FROM slack_inbox WHERE state='received'").fetchone()[0]
    neon_chat.take(conn, key, "지금 뭐해?", {"ts": f"{time.time():.6f}"})  # stopped before the inbox row was done
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('voice = "human_interface"', ""))
    serve(repo.root, conn, FakeWeb(), FakeSocket(conn), SocketModeResponse, once=True, emit=lambda **kv: None,
          pilot=False)
    assert not conn.execute("SELECT 1 FROM slack_outbox WHERE item_key=?", (f"chat:{key}",)).fetchone()
