"""A park resolved with `flow decide --file` also ends the checkpoint question asked for that park: the next
drive is not stopped by it (before: `waiting_for_question`), and a later answer to it is stale. In mode C the
decision file counts as `retry` for a check that could not run. Fake adapters, real checks, Git and drive."""

import json

from maestro import drive as drive_mod, questions
from maestro.examples.demo import prepare

from acceptance import answer, drive, single
from test_p7_parallel import setup_c


def _question(conn, run_id, qid):
    return questions._q(conn, run_id, qid)


def test_a_decision_file_ends_the_parks_question_and_the_run_goes_on(repo, tmp_path):
    tool = tmp_path / "tool.py"
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": "x = 1\n"}}}, check=[str(tool)])
    out = drive(repo, run_id)
    qid = out["outcome"]["question_id"]
    assert out["outcome"]["parked"] == "checks_environment_error" and _question(conn, run_id, qid)["state"] == "open"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "tool fixed, retry"}))
    assert _question(conn, run_id, qid)["state"] == "superseded"
    assert drive(repo, run_id)["state"] == "done"
    late = answer(repo, conn, run_id, qid, {"choice": "A"})              # the person answers in Slack later
    assert late["outcome"] != "applied"


def test_mode_c_a_decision_file_retries_a_check_that_could_not_run(repo, tmp_path):
    import sys
    tool = tmp_path / "tool.py"
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": "A = 1\n"}},
                                  "codex_lead#1": {"write": {"src/b/b.py": "B = 1\n"}}}, check=[str(tool)])
    out = drive_mod.drive(repo.root, conn, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "checks_environment_error", out
    tool.write_text(f"#!{sys.executable}\n")
    tool.chmod(0o755)
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "tool fixed, retry"}))
    assert drive_mod.drive(repo.root, conn, run_id)["state"] == "done"


def test_extra_review_round_by_decision_file(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    scenario = p.root / "orchestration" / "fake-scenario.json"
    doc = json.loads(scenario.read_text())
    doc["codex_reviewer#2"] = doc["codex_reviewer#1"]                  # round 2 finds F-01 again
    scenario.write_text(json.dumps(doc))
    out = drive_mod.drive(p.root, p.conn, run_id)
    assert out["decision_reason"] == "review_budget_exhausted"
    qid = out["outcome"]["question_id"]
    from maestro import reviews
    reviews.decide_run(p.root, p.conn, run_id, {"decision": "one more round", "extra_review_rounds": 1})
    assert _question(p.conn, run_id, qid)["state"] == "superseded"
    after = drive_mod.drive(p.root, p.conn, run_id)
    assert after["outcome"]["stopped"] == "lead_no_changes", after   # past the question: the lead's fix call ran


def test_a_decision_without_a_park_touches_no_question(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": "x = 1\n"}}})
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "noted", "extra_real_calls": 1}))
    assert not conn.execute("SELECT 1 FROM events WHERE run_id=? AND type='checkpoint_superseded'",
                            (run_id,)).fetchone()


# --- Codex review: regressions ----------------------------------------------------------------------------------

def test_a_park_that_needs_its_own_answer_keeps_its_question(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}},
                          extra_checks="timeout_seconds = 120\n", extra_config="\n[compute]\nbudget_seconds = 60\n")
    out = drive(repo, run_id)
    qid = out["outcome"]["question_id"]
    assert out["outcome"]["parked"] == "compute_budget_exceeded"
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "go"}))
    assert _question(conn, run_id, qid)["state"] == "open"             # only its answer approves


def _env_park(repo, tmp_path):
    tool = tmp_path / "tool.py"
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": "x = 1\n"}}}, check=[str(tool)])
    out = drive(repo, run_id)
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    return run_id, conn, out["outcome"]["question_id"]


def test_a_decision_naming_another_question_supersedes_nothing(repo, tmp_path):
    from maestro import reviews
    run_id, conn, qid = _env_park(repo, tmp_path)
    reviews.decide_run(repo.root, conn, run_id, {"decision": "x"}, question="Q-99")
    assert _question(conn, run_id, qid)["state"] == "open"


def test_mode_c_a_decision_naming_the_question_retries_too(repo, tmp_path):
    import sys
    from maestro import reviews
    tool = tmp_path / "tool.py"
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": "A = 1\n"}},
                                  "codex_lead#1": {"write": {"src/b/b.py": "B = 1\n"}}}, check=[str(tool)])
    out = drive_mod.drive(repo.root, conn, run_id)
    tool.write_text(f"#!{sys.executable}\n")
    tool.chmod(0o755)
    reviews.decide_run(repo.root, conn, run_id, {"decision": "tool fixed"}, question=out["outcome"]["question_id"])
    assert drive_mod.drive(repo.root, conn, run_id)["state"] == "done"


def test_a_resume_waiting_on_the_checkpoint_is_consumed(repo, tmp_path):
    from acceptance import ask
    run_id, conn, qid = _env_park(repo, tmp_path)
    other = ask(repo, conn, run_id, "Keep the old field name?")
    answer(repo, conn, run_id, other["question_id"], {"answer": "yes"})
    assert conn.execute("SELECT COUNT(*) FROM resumes WHERE run_id=? AND state='pending'", (run_id,)).fetchone()[0]
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "tool fixed, retry"}))
    assert not conn.execute("SELECT COUNT(*) FROM resumes WHERE run_id=? AND state='pending'", (run_id,)).fetchone()[0]
    assert conn.execute("SELECT 1 FROM events WHERE run_id=? AND type='task_resumed'", (run_id,)).fetchone()
