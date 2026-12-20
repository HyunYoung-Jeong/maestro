"""P6 fake Slack bridge: event fixtures, durable inbox/outbox, one apply path (no Slack, no tokens)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import MaestroError, questions, reviews, store
from maestro.cli import main
from maestro.slack_bridge import Bridge, FakeTransport

from test_questions import (DELEGATE, HUMAN, answer, ask, budget_exhausted_run, classify_as, committed_decision,
                            count, document, resumed_events)
from test_review_loop import setup_run

IDENT = {"workspace_id": "T0", "dm_channel": "D0", "approver_id": "U0"}
TOKEN = "xoxb-" + "1234567890-FAKEFAKEFAKE"


def bridge(repo, conn, ident=IDENT, where=None):
    path = where or repo.root.parent / "slack-approver.json"
    path.write_text(json.dumps(ident))
    cfg = repo.root / "orchestration" / "config.toml"
    if "[slack]" not in cfg.read_text():
        cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{path}"\n')
    return Bridge(repo.root, conn, FakeTransport())


def msg(eid, text, thread_ts=None, user="U0", channel="D0", team="T0", **extra):
    return {"type": "event_callback", "event_id": eid, "team_id": team,
            "event": {"type": "message", "channel": channel, "user": user, "text": text, "ts": f"{eid}.1",
                      "thread_ts": thread_ts, **extra}}


def button(run_id, qid, choice, message_ts, action_ts="9.9", ov=2, user="U0"):  # v2: the classifier's options
    return {"type": "block_actions", "team": {"id": "T0"}, "user": {"id": user}, "channel": {"id": "D0"},
            "message": {"ts": message_ts},
            "actions": [{"action_id": "choose", "value": f"{run_id}|{qid}|{ov}|{choice}", "action_ts": action_ts}]}


def asked(repo, b):
    """A budget question posted to Slack; returns (run_id, conn, qid, parent ts)."""
    run_id, conn = budget_exhausted_run(repo)
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="one more review round", text=f"lead log: {TOKEN}", checkpoint=True)["question_id"]
    b.sync()
    b.flush()
    ts = questions._q(conn, run_id, qid)["slack_ts"]
    assert ts
    return run_id, conn, qid, ts


def sent(b, kind=None):
    rows = b.conn.execute("SELECT * FROM slack_outbox WHERE state='sent'" + (" AND kind=?" if kind else ""),
                          (kind,) if kind else ()).fetchall()
    return [dict(r) for r in rows]


def test_three_questions_one_slack_message(repo):
    """§7 '질문 세 건, Slack 질문 한 건'."""
    run_id, conn = setup_run(repo, {})
    b = bridge(repo, conn)
    classify_as(repo, document(committed_decision(conn)), DELEGATE, HUMAN)
    ask(repo, run_id, issue="window close", tasks=("W-1",), options=[{"label": "save first"}, {"label": "close now"}])
    ask(repo, run_id, issue="internal storage", tasks=("W-2",))
    ask(repo, run_id, issue="review budget")
    assert b.sync() == 1 and b.flush()["sent"] == 1
    assert len(b.t.messages) == 1 and b.t.messages[0]["text"].startswith("Q-4 · review budget · 결정 요청")
    assert "A. 이번 run만 리뷰 1회 추가" in b.t.messages[0]["text"]


def test_followup_question_then_decision_resumes_exactly_once(repo):
    """§7 '되묻기·사람의 결정·재개'."""
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    plan = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))
    b.receive(msg("E1", "기존 테스트로는 왜 부족해?", ts))
    assert b.process()[0]["outcome"] == "clarify"
    assert reviews._limits(conn, run_id, plan)[0] == 1 and count(conn, "SELECT COUNT(*) FROM resumes") == 0
    assert questions._q(conn, run_id, qid)["state"] == "open"
    b.receive(msg("E2", "이번 run만 한 번 더", ts))
    res = b.process()[0]
    assert res["outcome"] == "applied" and res["run_state"] == "implementing"
    assert reviews._limits(conn, run_id, plan)[0] == 2 and len(resumed_events(conn, run_id)) == 1
    ev = json.loads(conn.execute("SELECT evidence FROM question_answers WHERE outcome='applied'").fetchone()[0])
    assert ev["verbatim"] == "이번 run만 한 번 더" and ev["user"] == "U0" and ev["dedup_key"] == "event:E2"
    b.flush()
    replies = [m for m in b.t.messages if m["thread_ts"] == ts]
    # received now; "resumed" only once a drive really starts work (autopilot, tests/test_acceptance_hitl.py)
    assert [m["text"] for m in replies][-1] == f"답변 접수: {qid} = A (후속 작업 대기 중, 실제로 시작되면 알려 드립니다)"
    assert not any(m["text"].startswith("작업 재개") for m in b.t.messages)


def test_redelivery_double_click_and_terminal_race_apply_once(repo):
    """§7 '중복·오래된 답·권한' (duplicates)."""
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    assert not b.receive(button(run_id, qid, "A", ts))["duplicate"]
    assert b.receive(button(run_id, qid, "A", ts))["duplicate"]              # double click: same action_ts
    assert b.receive(msg("E7", "이번만 한 번 더 해", ts))["ack"]
    assert b.receive(msg("E7", "이번만 한 번 더 해", ts))["duplicate"]       # Slack redelivery
    terminal = answer(repo, run_id, qid, {"choice": "A"})                      # the terminal wins the race
    results = b.process()
    assert terminal["outcome"] == "applied"
    assert [r["outcome"] for r in results] == ["duplicate", "duplicate"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 1
    assert len(resumed_events(conn, run_id)) == 1
    assert count(conn, "SELECT COUNT(*) FROM slack_inbox") == 2


@pytest.mark.parametrize("event", [
    msg("X1", "이번 run만 한 번 더", None, user="U-stranger"),
    msg("X2", "이번 run만 한 번 더", None, channel="C-public"),
    msg("X3", "이번 run만 한 번 더", None, team="T-other"),
    msg("X4", "이번 run만 한 번 더", None, bot_id="B1"),
    msg("X5", "이번 run만 한 번 더", None, subtype="message_changed"),
    msg("X6", "", None, subtype="message_deleted"),
])
def test_unknown_approver_dm_bots_edits_and_deletes_apply_zero(repo, event):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    event["event"]["thread_ts"] = ts
    b.receive(event)
    assert b.process()[0]["outcome"] == "ignored"
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0 and resumed_events(conn, run_id) == []


def test_stranger_button_applies_zero(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    b.receive(button(run_id, qid, "A", ts, user="U-stranger"))
    b.receive(button(run_id, qid, "A", "other.ts"))                    # a button not on that question
    assert [r["outcome"] for r in b.process()] == ["ignored", "ignored"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


@pytest.mark.parametrize("text", ["좋아", "A로 하되 테스트 하나 더 추가해"])
def test_ambiguous_or_conditional_answers_ask_for_confirmation(repo, text):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    b.receive(msg("E1", text, ts))
    assert b.process()[0]["outcome"] == "confirm"
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0
    b.flush()
    assert "확인이 필요합니다" in b.t.messages[-1]["text"] and b.t.messages[-1]["thread_ts"] == ts


def test_status_query_is_read_only(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    before = (store.last_seq(conn, run_id), store.get_run(conn, run_id)["state"])
    b.receive(msg("E1", "지금 어디까지 됐어?"))
    b.receive(msg("E2", "보고"))
    assert [r["outcome"] for r in b.process()] == ["status", "status"]
    assert (store.last_seq(conn, run_id), store.get_run(conn, run_id)["state"]) == before
    assert count(conn, "SELECT COUNT(*) FROM reports") == 0                 # the periodic cursor did not move
    b.flush()
    assert f"needs your decision: {qid}" in b.t.messages[-1]["text"]


def test_a_reply_under_a_question_that_says_status_stays_with_the_question(repo):  # F-19
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    b.receive(msg("E1", "Why does status matter here?", ts))
    out = b.process()[0]
    assert (out["outcome"], out.get("question_id")) == ("clarify", qid)


def test_stale_slack_answer_is_reported_back(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    with store.tx(conn):  # the options change after posting: a new option version
        conn.execute("UPDATE questions SET option_version=option_version+1 WHERE question_id=?", (qid,))
    b.receive(msg("E1", "이번 run만 한 번 더", ts))                     # a reply under the old message
    assert b.process()[0]["outcome"] == "stale"
    b.flush()
    assert "적용하지 않았습니다" in b.t.messages[-1]["text"]
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0


def test_fake_token_never_reaches_a_dm(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)          # the question text quotes a log line with a fake token
    b.receive(msg("E1", "보고"))
    b.process()
    b.flush()
    assert b.t.messages and all(TOKEN not in m["text"] for m in b.t.messages)
    assert any("[REDACTED]" in m["text"] for m in b.t.messages)


def test_disconnect_terminal_answer_then_reconnect_does_not_ask_again(repo):
    """§7 'Slack 단절과 복구'."""
    run_id, conn = setup_run(repo, {})
    b = bridge(repo, conn)
    b.t.connected = False
    classify_as(repo, HUMAN, HUMAN)
    q = ask(repo, run_id, issue="asked while offline")
    b.sync()
    assert b.flush()["pending"] == 1 and b.t.messages == []           # kept locally, nothing lost
    assert count(conn, "SELECT COUNT(*) FROM question_decisions") == 0  # a failed send is never an approval
    answer(repo, run_id, q["question_id"], {"choice": "A"})
    b.t.connected = True
    out = b.flush()
    assert out == {"sent": 0, "cancelled": 1, "failed": [], "deferred_s": 0, "pending": 0} and b.t.messages == []


def test_reconnect_reasks_in_the_same_thread(repo):
    b = bridge(repo, store.connect(repo.root / ".maestro"))
    run_id, conn, qid, ts = asked(repo, b)
    b.t.connected = False                     # replies sent now might be missed
    b.t.connected = True
    assert b.recover("reconnect-1") == 1 and b.recover("reconnect-1") == 0
    b.flush()
    assert b.t.messages[-1]["thread_ts"] == ts and "다시 답해 주세요" in b.t.messages[-1]["text"]


def test_unknown_post_outcome_is_reconciled_by_key_not_resent(repo):
    run_id, conn = setup_run(repo, {})
    b = bridge(repo, conn)
    classify_as(repo, HUMAN)
    q = ask(repo, run_id, issue="x")
    b.sync()
    b.t.fail_next = "unknown"
    assert b.flush()["pending"] == 1
    assert b.flush()["sent"] == 1
    assert len(b.t.messages) == 1                                        # delivered once
    assert questions._q(conn, run_id, q["question_id"])["slack_ts"] == b.t.messages[0]["ts"]


def test_approver_config_inside_the_repo_is_refused(repo):
    run_id, conn = setup_run(repo, {})
    with pytest.raises(MaestroError) as e:
        bridge(repo, conn, where=repo.root / "slack.json")
    assert e.value.code == "slack_config_in_repo"


# --- without slack_sdk (a base install) -----------------------------------------------------------
def test_missing_slack_sdk_is_a_clear_error(repo, monkeypatch, capsys):
    bridge(repo, store.connect(repo.root / ".maestro"))
    monkeypatch.setitem(sys.modules, "slack_sdk", None)
    capsys.readouterr()
    assert main(["slack", "serve", "--once"]) == 1
    err = json.loads(capsys.readouterr().out)["error"]
    assert err["code"] == "slack_sdk_missing" and "maestro-runtime[slack]" in err["message"]


def test_slack_test_modules_collect_without_slack_sdk():
    """Review #11: the SDK-dependent module is skipped, not a collection error, on a base install."""
    tests = Path(__file__).parent
    code = ("import sys, pytest; sys.modules['slack_sdk'] = None; sys.exit(pytest.main(["
            "'test_slack_real_transport.py', 'test_slack_live.py', 'test_slack_bridge.py',"
            " '-q', '-p', 'no:cacheprovider', '--collect-only', '-rs']))")
    r = subprocess.run([sys.executable, "-c", code], cwd=tests, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "test_slack_real_transport.py:" in r.stdout and "could not import 'slack_sdk'" in r.stdout
    assert "test_missing_slack_sdk_is_a_clear_error" in r.stdout
