"""ADR-0020: Slack as a conversation with Neon. Neon (human_interface) rewrites every runtime notice as a
chat message and answers free text; a confident reading as an answer is applied by the runtime through
the same path as a button. Facts in Neon's text must come from its inputs, else the runtime's text is sent."""

import json
import time

from maestro import autopilot, neon_chat, questions, store
from maestro.slack_bridge import Bridge, FakeTransport

from acceptance import calls
from test_acceptance_hitl import IDENT, parked, thread_reply, wait_state


def talk(repo, conn, scenario_extra=None, slack_extra=""):
    path = repo.root.parent / "slack-approver.json"
    path.write_text(json.dumps(IDENT))
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{path}"\nvoice = "human_interface"\n{slack_extra}')
    if scenario_extra:
        sc = repo.root / "orchestration" / "scenario.json"
        sc.write_text(json.dumps({**json.loads(sc.read_text()), **scenario_extra}))
    return Bridge(repo.root, conn, FakeTransport())


def confirm(b, eid="C1"):
    """Press the confirm button of the last proposal posted; returns the processed outcome."""
    post = next(m for m in reversed(b.t.messages) if m.get("buttons") and m["key"].startswith("proposal:"))
    [btn] = post["buttons"]
    run_id, qid, ov, choice = btn["value"].split("|")
    b.receive({"type": "block_actions", "team": {"id": "T0"}, "user": {"id": "U0"}, "channel": {"id": "D0"},
               "message": {"ts": post["ts"]},
               "actions": [{"action_id": f"choose:{choice}", "value": btn["value"], "action_ts": f"{eid}.9"}]})
    return b.process()[-1]


def top(eid, text, ts=None):
    """A top-level DM; its Slack ts (seconds) is now, i.e. after anything the fake transport posted."""
    return {"type": "event_callback", "event_id": eid, "team_id": "T0",
            "event": {"type": "message", "channel": "D0", "user": "U0", "text": text,
                      "ts": ts or f"{time.time():.6f}"}}


def test_facts_must_come_from_the_inputs():
    src = json.dumps({"sha": "3b2fbbfc35566c0e456798c34903b7609a3d30ca", "rounds": 2, "task": "T-1"})
    assert neon_chat.problems("단어 세기 작업을 리뷰 2번 했고 최종 커밋은 3b2fbbf입니다.", src) == []
    assert neon_chat.problems("리뷰를 세 번 했어요.", src) == []                      # words, not digits
    assert neon_chat.problems("리뷰 3번 했어요.", src) == ["not in the inputs: '3'"]
    assert neon_chat.problems("커밋 3b2fbbe입니다", src) == ["not in the inputs: '3b2fbbe'"]
    assert neon_chat.problems("T-1 작업과 Q-2 질문, r-9b4a797698b9 run", src) == [
        "internal id: 'T-1'", "internal id: 'Q-2'", "internal id: 'r-9b4a797698b9'"]   # ids mean nothing to people
    assert neon_chat.problems("lead-T-1-48f40947 호출, 지적 F-01", src) == [
        "internal id: 'lead-T-1-48f40947'", "internal id: 'F-01'"]
    assert neon_chat.problems("자세한 건 https://x.io 참고", src)[0].startswith("link or local path")
    assert neon_chat.problems("리뷰 ٣번", src) == ["a number written in another script"]


def test_every_notice_goes_out_in_neons_words_with_the_buttons_kept(repo):
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    said = "Codex가 짚은 문제 하나가 리뷰 안에 해결되지 않았어요. 한 번 더 고쳐 볼까요, 아니면 여기서 멈출까요?"
    b = talk(repo, conn, {"slack_voice:human_interface#1": {"output": {"text": said}}})
    b.sync()
    assert b.flush()["sent"] == 0 and b.t.messages == []          # held until Neon has written it
    assert neon_chat.work(repo.root, conn)["voiced"] == 1
    b.flush()
    [m] = b.t.messages
    assert m["text"] == said and [x["id"] for x in m["buttons"]] == ["A", "B"]
    inv = conn.execute("SELECT method, role FROM invocations WHERE run_id=? AND method='slack_voice'", (run_id,)).fetchall()
    assert [tuple(r) for r in inv] == [("slack_voice", "human_interface")]
    assert questions._q(conn, run_id, qid)["slack_ts"] == m["ts"]


def test_an_invented_number_sends_the_runtimes_own_text(repo):
    run_id, conn, out = parked(repo)
    b = talk(repo, conn, {"slack_voice:human_interface#1": {"output": {"text": "리뷰를 7번이나 했는데 안 끝났어요."}}})
    b.sync(), b.flush()
    neon_chat.work(repo.root, conn)
    b.flush()
    [m] = b.t.messages
    assert m["text"].startswith(f"{out['outcome']['question_id']} · checkpoint")
    row = conn.execute("SELECT state, detail FROM slack_voice").fetchone()
    tries = json.loads(row["detail"])["tries"]
    assert row["state"] == "failed" and tries[0]["rejected"] == ["not in the inputs: '7'"]
    assert len(tries) == 2 and calls(conn, run_id, "human_interface") == 2    # one retry, then the runtime text


def test_an_internal_id_gets_one_retry_naming_the_problem(repo):
    run_id, conn, out = parked(repo)
    fixed = "재개 기능 작업에서 남은 문제 하나가 리뷰 안에 해결되지 않았어요. 한 번 더 고쳐 볼까요?"
    b = talk(repo, conn, {"slack_voice:human_interface#1": {"output": {"text": "T-1에서 Q-2 결정이 필요해요."}},
                          "slack_voice:human_interface#2": {"output": {"text": fixed}}})
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    assert b.t.messages[0]["text"] == fixed
    prompts = [json.loads(r[0])["extra"]["prompt"] for r in conn.execute(
        "SELECT result FROM invocations WHERE method='slack_voice' ORDER BY id")]
    assert "rejected: internal id: 'T-1'; internal id: 'Q-2'" in prompts[1] and "rejected" not in prompts[0]
    packet = json.loads(conn.execute("SELECT result FROM invocations WHERE method='slack_voice'").fetchone()[0])
    names = json.loads(packet["extra"]["packet"]["run.json"])
    assert names["task_names"] == {"T-1": names["task_names"]["T-1"]} and names["task_names"]["T-1"]


def test_no_voice_in_time_sends_the_runtimes_text(repo, monkeypatch):
    run_id, conn, out = parked(repo)
    b = talk(repo, conn)
    b.sync(), b.flush()
    monkeypatch.setattr(neon_chat, "WAIT_S", 0)
    b.flush()
    assert b.t.messages[0]["text"].startswith(out["outcome"]["question_id"])
    assert calls(conn, run_id, "human_interface") == 0


def test_an_answer_in_other_words_is_proposed_by_neon_and_decided_by_the_persons_click(repo):
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    reply = "'이번 run만 리뷰 1회 추가'로 한 번 더 고쳐 보는 쪽으로 이해했어요. 아래 버튼으로 확정해 주세요."
    b = talk(repo, conn, {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요. 한 번 더 할까요?"}},
                          "slack_chat:human_interface#1": {"output": {"reply": reply, "intent": {
                              "run_id": run_id, "question_id": qid, "choice": "A", "confident": True}}}})
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    ts = questions._q(conn, run_id, qid)["slack_ts"]
    b.receive(thread_reply("E1", "음 그래 그렇게 해보자", ts))
    assert b.process()[0]["outcome"] == "neon"
    assert questions._q(conn, run_id, qid)["state"] == "open"        # nothing applied before Neon read it
    neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"        # Neon's reading decides nothing
    post = b.t.messages[-1]
    assert post["text"].endswith(reply) and post["thread_ts"] == ts and len(post["buttons"]) == 1
    assert "→ 진행: 리뷰 한 번 더" in post["text"] and not neon_chat._INTERNAL_ID.search(post["text"])
    assert confirm(b)["outcome"] == "applied"                        # the person's click does
    q = questions._q(conn, run_id, qid)
    assert q["state"] == "answered"
    row = conn.execute("SELECT source, outcome, evidence FROM question_answers WHERE run_id=?", (run_id,)).fetchone()
    evidence = json.loads(row["evidence"])
    assert (row["source"], row["outcome"]) == ("slack", "applied") and evidence["user"] == "U0"
    assert evidence["interpreted_by"]["role"] == "human_interface"
    assert evidence["interpreted_by"]["verbatim"] == "음 그래 그렇게 해보자"
    assert autopilot.status(conn, run_id)[0]["state"] == "pending"   # the runtime scheduled the resume
    assert autopilot.tick(repo.root, conn)["drives"] == [run_id]
    assert wait_state(conn, run_id, {"done"}) == "done"


def test_an_unsure_reading_applies_nothing_and_neon_asks_back(repo):
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    b = talk(repo, conn, {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요."}},
                          "slack_chat:human_interface#1": {"output": {"reply": "한 번 더 고칠지, 멈출지 중에 어느 쪽일까요?",
                                                                      "intent": {"run_id": run_id, "question_id": qid,
                                                                                 "choice": "A", "confident": False}}},
                          "slack_chat:human_interface#2": {"output": {"reply": "그 질문은 이미 없어요.", "intent": {
                              "run_id": run_id, "question_id": "Q-9", "choice": "A", "confident": True}}}})
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    ts = questions._q(conn, run_id, qid)["slack_ts"]
    b.receive(thread_reply("E1", "글쎄 비용이 좀 걱정인데", ts))
    b.receive(thread_reply("E2", "Q-9은 그냥 진행해", ts))
    b.process(), neon_chat.work(repo.root, conn), b.flush()
    assert questions._q(conn, run_id, qid)["state"] == "open"
    assert [m["text"] for m in b.t.messages[-2:]] == ["한 번 더 고칠지, 멈출지 중에 어느 쪽일까요?", neon_chat.NOT_APPLIED]
    # a confident reading of a question that is not open: the runtime says nothing was applied (N06)
    assert all(m["thread_ts"] == ts for m in b.t.messages[-2:])
    assert autopilot.status(conn, run_id) == []


def test_anything_said_at_the_top_level_gets_a_conversational_answer(repo):
    run_id, conn, out = parked(repo)
    answer = "열전도 작업이 리뷰에서 멈춰 있어요. 결정 하나를 기다리는 중입니다."
    b = talk(repo, conn, {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요."}},
                          "slack_chat:human_interface#1": {"output": {"reply": answer, "intent": None}}})
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    b.receive(top("E5", "지금 어떻게 돼가?"))
    assert b.process()[0]["outcome"] == "neon"
    neon_chat.work(repo.root, conn)
    b.flush()
    m = b.t.messages[-1]
    assert m["text"] == answer and m["thread_ts"] is None
    files = json.loads(conn.execute("SELECT result FROM invocations WHERE method='slack_chat'").fetchone()[0])
    packet = files["extra"]["packet"]
    assert json.loads(packet["message.json"])["text"] == "지금 어떻게 돼가?"
    assert [q["question_id"] for q in json.loads(packet["questions.json"])] == [out["outcome"]["question_id"]]
    assert json.loads(packet["run.json"])["summary"]["run_id"] == run_id     # this run only (F08)


def test_slack_talk_has_its_own_cap_and_still_talks_after_the_run_ended(repo):
    run_id, conn, out = parked(repo)
    b = talk(repo, conn, {"slack_voice:human_interface": {"output": {"text": "결정이 필요해요."}}},
             slack_extra="max_neon_calls_per_run = 1\n")
    b.sync(), b.flush(), neon_chat.work(repo.root, conn), b.flush()
    b.receive(top("E7", "상황 알려줘"))
    b.process()
    assert neon_chat.work(repo.root, conn)["chats"] == 1
    b.flush()
    assert b.t.messages[-1]["text"] == "지금은 답을 만들지 못했습니다. 잠시 뒤 다시 말씀해 주세요."
    assert calls(conn, run_id, "human_interface") == 1
    with store.tx(conn):
        conn.execute("UPDATE runs SET state='done' WHERE run_id=?", (run_id,))
    from maestro import specialists
    guard = specialists._guard(run_id, "chat-x", 2, False, "slack_chat", None)
    guard(conn)                                                       # a finished run may still be talked about


def test_serve_runs_neon_on_its_own_thread_and_acks_meanwhile(repo):
    import pytest
    pytest.importorskip("slack_sdk")
    from slack_sdk.socket_mode.response import SocketModeResponse
    from maestro.slack_bridge import serve
    from test_slack_real_transport import FakeSocket, FakeWeb, dm_envelope
    run_id, conn, out = parked(repo)
    said = "리뷰 예산을 다 썼는데 문제 하나가 남았어요. 한 번 더 고쳐 볼까요?"
    talk(repo, conn, {"slack_voice:human_interface#1": {"delay": 1.5, "output": {"text": said}}})
    web, sock = FakeWeb(), FakeSocket(conn, [dm_envelope("Ev1", "안녕")])
    assert serve(repo.root, conn, web, sock, SocketModeResponse, seconds=6, emit=lambda **kv: None, pilot=False) == 0
    assert sock.acks                                                  # the slow Neon call held no ACK back
    assert web.posted[0]["text"] == said
    assert conn.execute("SELECT state FROM slack_turns").fetchone()[0] == "done"   # "안녕" got an answer too
