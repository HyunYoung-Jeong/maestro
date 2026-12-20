"""v0.4.5 review integration scenarios (fake adapters at the model boundary; real runtime, Git, checks,
SQLite, detached drives, Slack bridge with a fake transport):

A  lead swap: the same task with Claude or Codex as lead, the other as reviewer, symmetric flow.
B  1-D steady heat conduction, T(x) = 300 + 100x K at x = 0, .25, .5, .75, 1: the unit (°C) is decided
   only by a person's Slack answer to a required open question, the rounding only by a retrieved
   document; a worker writes the test, a research worker leaves notes; the check really runs the
   produced code (midpoint 350 K = 76.85 °C); a review finding is fixed; Carbon writes a Korean
   summary that Claude and Codex both approve; result.md explains it all.
C  faults: a failed lead call retried once, a drive that died after the approval, a duplicate answer
   from the terminal and Slack, a held worker, a check that cannot run."""

import json
import sys
import time

import pytest

from maestro import autopilot, questions, store
from maestro.slack_bridge import Bridge, FakeTransport

from acceptance import answer, calls, drive, events, file_at, prompts, single, state
from test_acceptance_context import POLICY
from test_p8_specialists import claim, doc_out, sha
from test_review_loop import V1, V2

IDENT = {"workspace_id": "T0", "dm_channel": "D0", "approver_id": "U0"}


def finding(fid, criterion="AC-1", location="src/resume.py", **kw):
    return {"id": fid, "criterion": criterion, "severity": "blocking", "location": location, "condition": "c",
            "expected": "e", "observed": "o", "evidence": "ev", "verify": "v", **kw}


def slack(repo, conn):
    path = repo.root.parent / "slack-approver.json"
    path.write_text(json.dumps(IDENT))
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{path}"\n')
    return Bridge(repo.root, conn, FakeTransport())


def reply(eid, text, ts):
    return {"type": "event_callback", "event_id": eid, "team_id": "T0",
            "event": {"type": "message", "channel": "D0", "user": "U0", "text": text, "ts": f"{eid}.1", "thread_ts": ts}}


def settle(repo, conn, run_id, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        autopilot.tick(repo.root, conn)
        if not conn.execute("SELECT 1 FROM continuations WHERE run_id=? AND state NOT IN ('done','cancelled')",
                            (run_id,)).fetchone():
            return state(conn, run_id)
        time.sleep(0.3)
    log = repo.root / ".maestro" / "runs" / run_id / "autodrive.log"
    raise AssertionError(f"{state(conn, run_id)} {autopilot.status(conn, run_id)} {log.read_text()[-3000:]}")


# --- A: lead swap ------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["claude_lead", "codex_lead"])
def test_a_lead_swap_runs_the_same_flow_with_roles_mirrored(repo, mode):
    lead, rev = ("claude", "codex") if mode == "claude_lead" else ("codex", "claude")
    run_id, conn = single(repo, {f"{lead}_lead#1": {"write": {"src/resume.py": V1}},
                                 f"{rev}_reviewer#1": {"findings": [finding("F-01")]},
                                 f"{lead}_lead#2": {"write": {"src/resume.py": V2}}}, mode=mode)
    out = drive(repo, run_id)
    assert out["state"] == "done", out
    assert (calls(conn, run_id, f"{lead}_lead"), calls(conn, run_id, f"{rev}_reviewer")) == (2, 2)
    assert calls(conn, run_id, f"{rev}_lead") == 0 and calls(conn, run_id, f"{lead}_reviewer") == 0
    assert file_at(repo, run_id, "T-1", "src/resume.py") == V2 and "F-01" in prompts(repo, run_id)[1]
    assert events(conn, run_id, "findings_fix_verified")[0]["findings"][0]["finding_id"] == "F-01"


# --- B: heat conduction --------------------------------------------------------------------------------
ROUND = "ROUND-RULE-HX4"   # appears only in the retrieved rounding document
UNIT_Q = "출력 온도 단위를 K에서 °C로 바꿔도 되는가?"
HEAT_K = ("def table():\n    return [(x / 4, 300 + 100 * x / 4) for x in range(5)]\n")
HEAT_C = ("def table():\n    return [(x / 4, round(300 + 100 * x / 4 - 273.15, 2)) for x in range(5)]\n")
HEAT_C2 = ('UNIT = "°C"\n\n\n' + HEAT_C)
TEST = ("import runpy\n\n\ndef test_midpoint():\n"
        "    assert runpy.run_path('src/heat.py')['table']()[2] == (0.5, 76.85)\n")
CHECK = [sys.executable, "-c", "import runpy; r = runpy.run_path('src/heat.py')['table'](); "
                               "assert len(r) == 5 and r[2] == (0.5, 76.85) and r[0] == (0.0, 26.85), r"]
SUMMARY = "# 결과 요약\n\n1차원 정상 열전도 T(x)=300+100x K를 5개 지점에서 계산했고, 중앙 온도는 76.85 °C이다.\n"


def test_b_heat_conduction_supervised_only_through_slack(repo):
    delegate = {"workers": [{"id": "W-1", "kind": "write", "owned_paths": ["tests/test_heat.py"],
                             "prompt": "write a pytest for the midpoint"},
                            {"id": "W-2", "kind": "research", "prompt": "find the rounding rule; write notes.md"}]}
    decided = ["°C", ROUND]
    scenario = {
        "claude_lead#1": {"write": {"src/heat.py": HEAT_K},
                          "if_prompt": [{"contains": decided, "write": {"src/heat.py": HEAT_C,
                                                                        "maestro-delegate.json": json.dumps(delegate)}}]},
        "claude_worker#1": {"write": {"tests/test_heat.py": TEST}},
        "claude_research#1": {"write": {"notes.md": f"rounding: {ROUND} two decimals\n"}},
        "codex_reviewer#1": {"findings": [finding("F-01", location="src/heat.py", observed="no unit label")]},
        "claude_lead#2": {"write": {"src/heat.py": HEAT_K},
                          "if_prompt": [{"contains": decided + ["F-01"], "write": {"src/heat.py": HEAT_C2}}]},
        "academic_writer#1": doc_out([claim("task:T-1:src/heat.py", sha(HEAT_C2))], text=SUMMARY),
        "doc_review:claude_reviewer#1": {"findings": []}, "doc_review:codex_reviewer#1": {"findings": []},
    }
    job = {"job_id": "S-1", "kind": "document", "purpose": "Carbon: 결과를 한국어로 요약", "depends_on": ["T-1"],
           "inputs": ["task:T-1", "task:T-1:src/heat.py"], "when": "after_review", "required": True, "budget": 6,
           "reviewers": ["claude", "codex"], "output": "docs/summary_ko.md"}
    run_id, conn = single(
        repo, scenario, topic="heat", check=CHECK, deliverable="heat conduction temperature table",
        request="1차원 정상 열전도: T(x)=300+100x K를 x=0..1 다섯 점에서 표로 출력하라.\n".encode(),
        docs={"orchestration/memory-policy.yaml": POLICY,
              "docs/memory/knowledge/heat-table-rounding.md":
                  f"# Heat conduction table rounding\n\nheat conduction table temperatures are rounded to two "
                  f"decimals ({ROUND}). 온도 출력은 소수 둘째 자리에서 반올림한다.\n"},
        brief_changes={"goal": "1-D steady heat conduction table", "open_questions": [UNIT_Q]},
        plan_changes={"specialist_jobs": [job]})
    # the run asks the person first: nothing runs before the unit is decided
    [q] = questions.listing(conn, run_id)["questions"]
    assert q["text"] == UNIT_Q and state(conn, run_id) == "needs_decision"
    b = slack(repo, conn)
    assert b.sync() == 1 and b.flush()["sent"] == 1
    ts = questions._q(conn, run_id, q["question_id"])["slack_ts"]
    b.receive(reply("Eh1", "네, °C로 바꿔도 됩니다", ts))
    assert b.process()[0]["outcome"] == "applied"
    assert calls(conn, run_id, "claude_lead") == 0                     # no work yet: the autopilot starts it
    assert settle(repo, conn, run_id) == "done"
    b.flush()
    texts = [m["text"] for m in b.t.messages]
    assert sum(t.startswith("작업 재개") for t in texts) == 1 and "완료" in texts[-1]
    # what each participant received and did
    first, fix = prompts(repo, run_id)
    for p in (first, fix):
        assert ROUND in p and "°C로 바꿔도 됩니다" in p and "[human:slack]" in p
    assert "F-01" in fix
    assert (calls(conn, run_id, "claude_lead"), calls(conn, run_id, "codex_reviewer", "review")) == (2, 2)
    assert calls(conn, run_id, "codex_reviewer", "doc_review") == calls(conn, run_id, "claude_reviewer", "doc_review") == 1
    assert calls(conn, run_id, "claude_worker") == calls(conn, run_id, "claude_research") == 1
    assert calls(conn, run_id, "academic_writer") == 1
    final = file_at(repo, run_id, "T-1", "src/heat.py")
    assert final == HEAT_C2 and file_at(repo, run_id, "T-1", "tests/test_heat.py") == TEST
    vals = conn.execute("SELECT passed FROM validations WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    assert [v[0] for v in vals] == [1, 1]                               # the check ran the real code twice
    reviews_ = conn.execute("SELECT reviewer, blocking FROM document_reviews WHERE run_id=? ORDER BY rowid",
                            (run_id,)).fetchall()
    assert sorted(map(tuple, reviews_)) == [("claude", 0), ("codex", 0)]
    summary = repo.root / ".maestro" / "runs" / run_id / "specialists"
    assert any("76.85 °C" in p.read_text("utf-8") for p in summary.rglob("*.md"))
    md = (repo.root / ".maestro" / "runs" / run_id / "result.md").read_text("utf-8")
    final_sha = events(conn, run_id, "completion_verified")[-1]["candidate_sha"]
    for needle in (final_sha, "slack", "W-1", "S-1", "F-01", "verified on"):
        assert needle in md, needle
    metrics = json.loads((repo.root / ".maestro" / "runs" / run_id / "metrics.json").read_text())
    assert metrics["run_id"] == run_id


# --- C: faults -------------------------------------------------------------------------------------------
def test_c1_a_failed_lead_call_is_retried_once_on_request(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"failure": "timeout"}, "claude_lead#2": {"write": {"src/resume.py": V2}}})
    out = drive(repo, run_id)
    assert out["outcome"]["stopped"] == "lead_call_failed" and calls(conn, run_id, "claude_lead") == 1
    assert drive(repo, run_id)["outcome"]["stopped"] == "lead_call_failed"   # no silent retry
    assert calls(conn, run_id, "claude_lead") == 1
    assert drive(repo, run_id, retry_failed_lead=True)["state"] == "done" and calls(conn, run_id, "claude_lead") == 2


def test_c2_a_drive_that_died_after_the_approval_is_rerun_and_finishes_once(repo, monkeypatch):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                 "codex_reviewer#1": {"findings": [finding("F-01")]},
                                 "claude_lead#2": {"write": {"src/resume.py": V2}}},
                          budget={"max_review_rounds": 1, "max_review_calls": 1})
    qid = drive(repo, run_id)["outcome"]["question_id"]
    answer(repo, conn, run_id, qid, {"choice": "A"})
    monkeypatch.setattr(autopilot, "SPAWN_GRACE_S", 0)
    assert autopilot.tick(repo.root, conn, spawn=lambda root, rid: 2 ** 22 + 7)["drives"] == [run_id]  # it "died"
    assert autopilot.status(conn, run_id)[0]["state"] == "spawning" and calls(conn, run_id, "claude_lead") == 1
    assert settle(repo, conn, run_id) == "done"
    assert calls(conn, run_id, "claude_lead") == 2 and len(events(conn, run_id, "continuation_done")) == 1


def test_c3_terminal_and_slack_answers_to_one_question_apply_once(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                 "codex_reviewer#1": {"findings": [finding("F-01")]},
                                 "claude_lead#2": {"write": {"src/resume.py": V2}}},
                          budget={"max_review_rounds": 1, "max_review_calls": 1})
    qid = drive(repo, run_id)["outcome"]["question_id"]
    b = slack(repo, conn)
    b.sync(), b.flush()
    assert answer(repo, conn, run_id, qid, {"choice": "A"})["outcome"] == "applied"
    b.receive(reply("Ec3", "이번 run만 한 번 더", questions._q(conn, run_id, qid)["slack_ts"]))
    assert b.process()[0]["outcome"] != "applied"
    assert len(autopilot.status(conn, run_id)) == 1                     # one decision, one continuation
    assert settle(repo, conn, run_id) == "done" and calls(conn, run_id, "claude_lead") == 2


def test_c4_a_worker_that_strays_is_held_and_never_merged(repo):
    req = {"workers": [{"id": "W-1", "kind": "write", "owned_paths": ["tests/test_x.py"], "prompt": "add a test"}]}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2, "maestro-delegate.json": json.dumps(req)}},
                                 "claude_worker#1": {"write": {"tests/test_x.py": "x = 1\n", "src/stray.py": "y = 2\n"}}})
    assert drive(repo, run_id)["state"] == "done"
    [fin] = events(conn, run_id, "worker_finished")
    assert fin["merged"] is False and fin["held"] is True
    assert file_at(repo, run_id, "T-1", "src/stray.py") is None and file_at(repo, run_id, "T-1", "tests/test_x.py") is None


def test_c5_a_check_that_cannot_run_asks_a_person_and_costs_no_fix_call(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}},
                          check=["/nonexistent/maestro-check-binary"])
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "checks_environment_error"
    assert calls(conn, run_id, "claude_lead") == 1 and questions._q(conn, run_id, out["outcome"]["question_id"])
