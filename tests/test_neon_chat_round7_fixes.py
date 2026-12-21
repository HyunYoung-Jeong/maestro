"""Regression tests for the sixth and seventh Codex re-reviews of ADR-0020 (confirm-button path): each round-6 test
fails on 14b251f, each round-7 test (N55 words, N64, N66, N67) on 2a8dcda."""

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


def test_n56_n61_n62_a_proposal_goes_under_its_question_and_a_word_where_the_person_wrote(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    with store.tx(conn):
        enqueue(conn, "report:x", run_id, None, "report", "보고")
        conn.execute("UPDATE slack_outbox SET state='sent', slack_ts='777.000001' WHERE item_key='report:x'")
    b.receive(reply("E1", "그래 진행해", "777.000001"))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    post = next(m for m in b.t.messages if m["key"].startswith("proposal:"))
    assert post["thread_ts"] == ts                                  # never a report thread: one place per decision
    note = b.t.messages[-1]
    assert note["text"] == neon_chat.ELSEWHERE and note["thread_ts"] == "777.000001"
    b.receive(reply("E2", "A", "777.000001"))                        # a report thread never decides directly
    b.process()
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_n57_a_click_after_another_choice_was_made_hears_back(repo):
    run_id, conn, qid, b, ts = _proposed(repo, choice="B", text="보류해")
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    confirm(b)
    assert conn.execute("SELECT 1 FROM slack_outbox WHERE item_key LIKE '%:stale:action:%'").fetchone()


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


def test_n55_an_expired_proposal_drops_neons_words_too(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "'이번 run만 리뷰 1회 추가'로 이해했어요. 아래 버튼으로 확정해 주세요.",
                                               choice="A")})
    b.receive(reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn)
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    b.flush()
    post = next(m for m in reversed(b.t.messages) if m["key"].startswith("proposal:"))
    assert "버튼" not in post["text"].replace(neon_chat.EXPIRED, "")


def test_n64_an_interrupted_voice_off_restart_leaves_the_message_answerable(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": {"output": {"reply": "작업 중이에요.", "intent": None}}})
    b.receive(top("E1", "지금 뭐해?"))
    key = conn.execute("SELECT dedup_key FROM slack_inbox WHERE state='received'").fetchone()[0]
    neon_chat.take(conn, key, "지금 뭐해?", {"ts": f"{time.time():.6f}"})  # stopped before the inbox row was done
    neon_chat.retire(conn)                                     # a voice-off restart that stopped before processing
    b.process(), neon_chat.work(repo.root, conn), b.flush()   # voice back on
    assert b.t.messages[-1]["text"] == "작업 중이에요."


def test_n66_neon_words_that_name_another_option_are_left_out(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {"slack_chat:human_interface#1": intent(
        r, q, "'이 작업 보류'로 이해했어요.", choice="A")})
    b.receive(reply("E1", "그래", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    text = b.t.messages[-1]["text"]
    assert text.startswith("선택: 이번 run만 리뷰 1회 추가") and "보류" not in text


def test_n67_product_names_stay_in_the_decision_line():
    text = neon_chat.proposal_text("", "[r-0123456789ab] S3 대신 R2를 사용할까요? F-01", {"label": "예"}, ["아니오"],
                                   {"q-1"})
    assert "결정: S3 대신 R2를 사용할까요?" in text and "r-0123" not in text and "F-01" not in text
