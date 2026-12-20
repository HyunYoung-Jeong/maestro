"""Regression tests for the Codex review of the v0.4.5 review fixes (F01-F11). Fake adapters only."""

import fcntl
import json
import os
import subprocess
import sys

import pytest

from maestro import MaestroError, autopilot, drive as drive_mod, questions, reviews, store, workers

from acceptance import answer, calls, drive, events, single, state
from test_acceptance_integration import finding
from test_p7_parallel import A2, B1, setup_c
from test_review_loop import V1, V2, implement, respond, review, wait_done

TOKEN = "xoxb-" + "1234567890-FAKEFAKEFAKE"


def test_f01_a_spawned_drive_never_gets_the_slack_tokens(repo, monkeypatch):
    seen = {}

    class P:
        pid = 4242
    monkeypatch.setenv("MAESTRO_SLACK_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1-A0-123-abc")
    run_id, _ = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}})
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: seen.update(k) or P())
    assert autopilot.spawn_drive(repo.root, run_id) == 4242
    assert not [k for k in seen["env"] if "SLACK" in k.upper()] and "PATH" in seen["env"]


def test_f02_a_worker_prompt_with_a_secret_is_never_sent(repo):
    req = {"workers": [{"id": "W-1", "kind": "research", "prompt": f"use token {TOKEN}"}]}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2, "maestro-delegate.json": json.dumps(req)}}})
    out = drive(repo, run_id)
    assert out["outcome"]["stopped"] == "packet_blocked" and calls(conn, run_id, "claude_research") == 0
    assert not conn.execute("SELECT 1 FROM delegations WHERE run_id=?", (run_id,)).fetchone()


def test_f02_a_worker_entry_without_an_id_is_refused(repo):
    req = {"workers": [{"kind": "research", "prompt": "look around"}]}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2, "maestro-delegate.json": json.dumps(req)}}})
    assert drive(repo, run_id)["outcome"]["stopped"] == "invalid_delegation"


def budget_parked(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                 "codex_reviewer#1": {"findings": [finding("F-01")]},
                                 "claude_lead#2": {"write": {"src/resume.py": V2}}},
                          budget={"max_review_rounds": 1, "max_review_calls": 1})
    return run_id, conn, drive(repo, run_id)["outcome"]["question_id"]


def test_f03_a_crash_between_the_answer_and_its_resume_is_finished_by_the_next_tick(repo, monkeypatch):
    run_id, conn, qid = budget_parked(repo)
    real = questions.consume_resumes

    def crash(*a, **k):
        raise KeyboardInterrupt  # the process dies right after the answer's commit
    monkeypatch.setattr(questions, "consume_resumes", crash)
    with pytest.raises(KeyboardInterrupt):
        answer(repo, conn, run_id, qid, {"choice": "A"})
    assert state(conn, run_id) == "needs_decision" and autopilot.status(conn, run_id)[0]["state"] == "pending"
    monkeypatch.setattr(questions, "consume_resumes", real)
    spawned = []
    assert autopilot.tick(repo.root, conn, spawn=lambda root, rid: spawned.append(rid) or 2 ** 22 + 9)["drives"] == [run_id]
    assert spawned == [run_id] and state(conn, run_id) == "implementing"


def test_f04_a_second_drive_never_steals_a_live_drives_continuations(repo):
    run_id, conn, qid = budget_parked(repo)
    answer(repo, conn, run_id, qid, {"choice": "A"})
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with store.tx(conn):
            conn.execute("UPDATE continuations SET state='running', pid=? WHERE run_id=?", (other.pid, run_id))
        lock = open(repo.root / ".maestro" / "runs" / run_id / "drive.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the other drive holds the run
        out = autopilot.autodrive(repo.root, conn, run_id)
        assert out["outcome"]["stopped"] == "drive_busy"
        [row] = autopilot.status(conn, run_id)
        assert row["state"] == "running" and row["pid"] == other.pid
        lock.close()
    finally:
        other.kill()
        other.wait()


def needs_user_park(repo):
    from test_review_loop import setup_run
    run_id, conn = setup_run(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"findings": [finding("F-01")]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "needs_user"}])["state"] == "needs_decision"
    q = questions.ensure_checkpoint(repo.root, conn, run_id)
    dismiss = next(o["id"] for o in q["options"] if (o.get("effect") or {}).get("findings") == "dismiss")
    return run_id, conn, q["question_id"], dismiss, r["jobs"][0]["job_id"]


def test_f06_f07_a_dismissal_is_recorded_and_owes_no_fix(repo):
    run_id, conn, qid, dismiss, job = needs_user_park(repo)
    assert answer(repo, conn, run_id, qid, {"choice": dismiss})["outcome"] == "applied"
    assert state(conn, run_id) == "done"
    assert "F-01" in reviews._disputed(conn, job)                      # never a fix call or a fix prompt later
    assert events(conn, run_id, "findings_dismissed")[0]["findings"] == [{"job_id": job, "finding_id": "F-01"}]


def test_f06_a_dismissal_never_completes_on_changed_inputs(repo):
    run_id, conn, qid, dismiss, _ = needs_user_park(repo)
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    (wt / "src" / "resume.py").write_text("changed by hand\n")         # the reviewed candidate is stale now
    answer(repo, conn, run_id, qid, {"choice": dismiss})
    assert state(conn, run_id) != "done"
    assert not events(conn, run_id, "completion_verified")


def test_f05_open_questions_are_registered_by_a_drive_after_a_crash_in_submit(repo, monkeypatch):
    real = questions.register_open_questions
    monkeypatch.setattr(questions, "register_open_questions", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}}, brief_changes={"open_questions": ["OK?"]})
    monkeypatch.setattr(questions, "register_open_questions", real)
    conn = store.connect(repo.root / ".maestro")
    [run_id] = [r[0] for r in conn.execute("SELECT run_id FROM runs")]
    out = drive(repo, run_id)
    assert [q["text"] for q in questions.listing(conn, run_id)["questions"]] == ["OK?"]
    assert out["state"] == "needs_decision" and calls(conn, run_id, "claude_lead") == 0
    drive(repo, run_id)
    assert len(questions.listing(conn, run_id)["questions"]) == 1      # never asked twice


def test_f05_too_many_options_are_refused_at_submit(repo):
    oq = {"id": "OQ-1", "text": "pick", "required": True, "options": [{"label": f"o{i}"} for i in range(26)]}
    with pytest.raises(AssertionError) as e:
        single(repo, {}, brief_changes={"open_questions": [oq]})
    assert "invalid_brief" in str(e.value)


def test_f08_no_worker_call_once_the_run_is_cancelled(repo, monkeypatch):
    req = {"workers": [{"id": "W-1", "kind": "research", "prompt": "look"}]}
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2, "maestro-delegate.json": json.dumps(req)}}})
    real = workers.take_request

    def cancel_first(wt):
        other = store.connect(repo.root / ".maestro")
        with store.tx(other):
            store.apply_transition(other, run_id, "cancel", {"by": "test"})
        return real(wt)
    monkeypatch.setattr(workers, "take_request", cancel_first)
    drive(repo, run_id)
    assert calls(conn, run_id, "claude_research") == 0 and state(conn, run_id) == "cancelled"


def test_f09_a_crash_in_a_parallel_lead_thread_stops_the_drive(repo, monkeypatch):
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": A2}},
                                  "codex_lead#1": {"write": {"src/b/b.py": B1}}})
    real = workers.run
    monkeypatch.setattr(workers, "run", lambda root, c, run, task, *a: (_ for _ in ()).throw(KeyError("id"))
                        if task["task_id"] == "T-1" else real(root, c, run, task, *a))
    out = drive_mod.drive(repo.root, conn, run_id)
    assert out["outcome"]["stopped"] == "lead_thread_error" and "KeyError" in out["outcome"]["message"]
    assert not conn.execute("SELECT 1 FROM ready_records WHERE run_id=? AND task_id='T-1'", (run_id,)).fetchone()


def test_f10_a_check_that_could_not_run_runs_again_after_the_environment_is_fixed(repo, tmp_path):
    tool = tmp_path / "check-tool.py"
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": A2}},
                                  "codex_lead#1": {"write": {"src/b/b.py": B1}}}, check=[str(tool)])
    out = drive_mod.drive(repo.root, conn, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "checks_environment_error", out
    tool.write_text(f"#!{sys.executable}\n")
    tool.chmod(0o755)
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    retry = next(o["id"] for o in json.loads(q["options"]) if o.get("template") == "retry")
    assert answer(repo, conn, run_id, q["question_id"], {"choice": retry})["outcome"] == "applied"
    assert drive_mod.drive(repo.root, conn, run_id)["state"] == "done"
    assert calls(conn, run_id, "claude_lead") == calls(conn, run_id, "codex_lead") == 1   # no lead call for an env fix


def test_f11_a_review_that_is_merely_busy_never_parks_the_run(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V2}}})
    plan = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))
    with store.tx(conn):
        store.apply_transition(conn, run_id, "lead_packet_received", {})
    assert drive_mod._park(repo.root, conn, run_id, plan, ["T-1"], {"state": "validating", "validation": "in_progress"}) is None
    assert state(conn, run_id) == "implementing"
