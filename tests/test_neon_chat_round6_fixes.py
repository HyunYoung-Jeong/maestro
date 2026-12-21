"""Neon proposes, the person's click decides (ADR-0020 amendment 6). Each fails on d12b88a."""

import json

from maestro import neon_chat, questions

from test_acceptance_hitl import thread_reply
from test_neon_chat import confirm, top
from test_neon_chat_review_fixes import intent, posted_question


def test_a_confident_reading_decides_nothing_until_the_click(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, "한 번 더 하는 쪽으로 이해했어요.", choice="A")})
    b.receive(top("E1", "그래 한 번 더 해"))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert not conn.execute("SELECT 1 FROM question_answers").fetchone()
    post = next(m for m in b.t.messages if m["key"].startswith("proposal:"))
    assert post["thread_ts"] == ts and [x["id"] for x in post["buttons"]] == ["A"]   # under the question
    assert b.t.messages[-1]["text"] == neon_chat.ELSEWHERE and not b.t.messages[-1].get("thread_ts")
    assert "확정" in post["buttons"][0]["label"] and "리뷰 예산을 모두 썼는데" in post["text"]
    assert confirm(b)["outcome"] == "applied"


def test_a_click_on_a_proposal_after_the_decision_was_made_elsewhere_is_stale(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    questions.apply_answer(repo.root, conn, run_id, qid, {"choice": "A"}, source="terminal", answer_key="t",
                           evidence={})                  # decided in the terminal before the click
    assert confirm(b)["outcome"] in ("stale", "duplicate")
    assert conn.execute("SELECT COUNT(*) FROM question_answers WHERE outcome='applied'").fetchone()[0] == 1


def test_a_proposal_button_only_confirms_the_option_it_proposed(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A")})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    post = b.t.messages[-1]
    ov = post["buttons"][0]["value"].split("|")[2]
    b.receive({"type": "block_actions", "team": {"id": "T0"}, "user": {"id": "U0"}, "channel": {"id": "D0"},
               "message": {"ts": post["ts"]}, "actions": [{"action_id": "choose:B", "value":
                                                           f"{run_id}|{qid}|{ov}|B", "action_ts": "9.9"}]})
    assert b.process()[-1]["outcome"] == "invalid"
    assert questions._q(conn, run_id, qid)["state"] == "open"


def test_a_reply_under_a_proposal_is_about_its_decision(repo):
    run_id, conn, qid, b, ts = posted_question(repo, lambda r, q: {
        "slack_chat:human_interface#1": intent(r, q, choice="A"),
        "slack_chat:human_interface#2": {"output": {"reply": "네, 보류도 가능해요.", "intent": None}}})
    b.receive(thread_reply("E1", "그래 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    b.receive(thread_reply("E2", "잠깐, 보류도 돼?", b.t.messages[-1]["ts"]))
    b.process()
    assert conn.execute("SELECT question_id FROM slack_turns WHERE turn_key LIKE '%E2%'").fetchone()[0] == qid


def test_n48_finding_ids_without_a_hyphen_never_reach_the_person():
    src = json.dumps({"finding": "F01", "q": "Q1"})
    assert neon_chat.problems("F01 지적을 고칠까요?", src) == ["internal id: 'F01'"]
    assert neon_chat.problems("Q1 결정", src) == ["internal id: 'Q1'"]
    assert neon_chat.problems("파이썬 3.12에서 돌아가요", json.dumps({"v": "3.12"})) == []
