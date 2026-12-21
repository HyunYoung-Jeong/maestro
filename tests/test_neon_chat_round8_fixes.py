"""Regression tests for the eighth Codex re-review of ADR-0020: each fails on 6b9b61f."""

import json

from maestro import neon_chat, questions, store

from test_neon_chat import confirm
from test_neon_chat_review_fixes import intent, posted_question
from test_neon_chat_round7_fixes import reply


def _free(repo, scenario):
    run_id, conn, qid, b, ts = posted_question(repo, scenario)
    with store.tx(conn):
        conn.execute("UPDATE questions SET options='[]' WHERE run_id=? AND question_id=?", (run_id, qid))
    return run_id, conn, qid, b, ts


def test_n71_a_short_reply_to_neons_follow_up_decides_nothing(repo):
    run_id, conn, qid, b, ts = _free(repo, lambda r, q: {
        "slack_chat:human_interface#1": {"output": {"reply": "출력 형식을 바꿀지 묻는 거예요. 예시를 보여 드릴까요?",
                                                    "intent": None}},
        "slack_chat:human_interface#2": {"output": {"reply": "예시는 이래요.", "intent": None}}})
    for eid, text in (("E1", "무슨 뜻이야"), ("E2", "네")):
        b.receive(reply(eid, text, ts))
        b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert not conn.execute("SELECT 1 FROM question_answers").fetchone()


def test_n71_a_free_answer_is_the_persons_words_confirmed_by_a_click(repo):
    run_id, conn, qid, b, ts = _free(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "그렇게 기록할게요.", answer="빈 리스트면 오류")})
    b.receive(reply("E1", "빈 리스트면 오류로 해 줘", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"
    post = b.t.messages[-1]
    assert post["key"].startswith("proposal:") and post["text"].startswith("선택: 빈 리스트면 오류로 해 줘")
    assert confirm(b)["outcome"] == "applied"
    row = conn.execute("SELECT evidence FROM question_answers WHERE outcome='applied'").fetchone()
    ev = json.loads(row[0])
    assert ev["verbatim"] == "빈 리스트면 오류로 해 줘" and ev["interpreted_by"]["role"] == neon_chat.ROLE


def test_n72_the_note_elsewhere_promises_no_button():
    assert "버튼" not in neon_chat.ELSEWHERE


def test_n74_a_stale_notice_survives_a_restart_mid_click(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="B")})
    b.receive(reply("E1", "보류해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    post = next(m for m in reversed(b.t.messages) if m["key"].startswith("proposal:"))
    btn = post["buttons"][0]
    b.receive({"type": "block_actions", "team": {"id": "T0"}, "user": {"id": "U0"}, "channel": {"id": "D0"},
               "message": {"ts": post["ts"]}, "actions": [{"action_id": "choose:B", "value": btn["value"],
                                                           "action_ts": "1.1"}]})
    key = conn.execute("SELECT dedup_key FROM slack_inbox WHERE state='received'").fetchone()[0]
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "B", "option_version": int(btn["value"].split("|")[2])},
                           source="slack", answer_key=f"slack:{key}", evidence={})  # recorded, then the process died
    b.process()
    assert conn.execute("SELECT 1 FROM slack_outbox WHERE item_key LIKE '%:stale:action:%'").fetchone()


def test_n75_the_retry_template_says_what_it_does():
    assert neon_chat.effect_word({"label": "다시 시도", "template": "retry"}) != \
        neon_chat.effect_word({"label": "다시 시도"})


def test_n77_an_option_letter_in_italics_is_still_an_id():
    files = {"q.json": json.dumps({"options": [{"id": "A"}, {"id": "B"}]})}
    assert neon_chat.problems("보류하려면 _A_ 라고 답해 주세요.", files["q.json"], neon_chat._ids(files))


def test_n78_neons_history_reads_what_an_expired_proposal_showed(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "'이번 run만 리뷰 1회 추가'로 이해했어요.", choice="A")})
    b.receive(reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn)
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})
    b.flush()
    shown = [h["text"] for h in neon_chat._history(conn, run_id) if neon_chat.EXPIRED in h["text"]]
    assert shown and neon_chat.CONFIRM_HINT not in shown[0] and "이해했어요" not in shown[0]


def test_n79_a_stop_signal_reaches_the_worker_before_the_loop_ends(repo):
    stop = []
    w = neon_chat.Worker(repo.root, lambda: bool(stop))
    stop.append(1)
    w.kick()
    assert w.busy is None
    w.close()


def test_n67_engineering_terms_and_single_letters_stay_in_the_decision_line():
    text = neon_chat.proposal_text("", "[r-0123456789ab] UTF-8 대신 SHA-256 A안으로 갈까요? F-01", {"label": "예"},
                                   ["아니오"], {"a", "b"})
    assert "결정: UTF-8 대신 SHA-256 A안으로 갈까요?" in text
