"""R5 (ADR-0026): detached checks survive a stopped drive (the next drive reattaches or reads the result), and
a check longer than `[compute] budget_seconds` waits for a person's approval before it runs. Fake adapters at
the model boundary; real checks, process groups, Git, questions and drive."""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from maestro import MaestroError, drive as drive_mod, questions, reviews
from maestro.adapters import base as adapter_base

from acceptance import answer, drive, single
from conftest import git
from test_p7_parallel import setup_c

DETACHED = 'detached = true\noutputs = true\n'


def counted(tmp_path, seconds=0.0, metric=1):
    """A check that appends a line to a counter outside the tree, sleeps, then writes a metric."""
    counter = tmp_path / "count.txt"
    return counter, [sys.executable, "-c", (
        "import os, pathlib, time, sys; "
        f"open({str(counter)!r}, 'a').write('x\\n'); print('started', flush=True); time.sleep({seconds}); "
        f"pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text('{{\"m\": {metric}}}')")]


def results(conn, run_id):
    return [json.loads(r[0]) for r in conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT"
                                                   " NULL ORDER BY id", (run_id,))]


def worktrees(repo):
    out = subprocess.run(["git", "-C", str(repo.root), "worktree", "list"], capture_output=True, text=True).stdout
    return [ln for ln in out.splitlines() if "-detached-" in ln]


def test_a_detached_check_runs_and_records_like_any_check(repo, tmp_path):
    counter, check = counted(tmp_path)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=check,
                          extra_checks=DETACHED)
    assert drive(repo, run_id)["state"] == "done"
    (c,) = results(conn, run_id)[0]
    assert c["status"] == "passed" and c["detached"] is True and c["metrics"] == {"m": 1}
    assert b"started" in (repo.root / ".maestro" / "runs" / run_id / c["log"]).read_bytes()
    assert counter.read_text() == "x\n" and not worktrees(repo)


# --- a stopped drive -----------------------------------------------------------------------------------------

def _start_in_child(repo, run_id, check, entry):
    """A drive stand-in: a separate process starts the detached check, then is killed (SIGKILL: no cleanup)."""
    code = ("import json, sys; from pathlib import Path; from maestro import reviews; "
            "a = json.loads(sys.argv[1]); "
            "reviews._run_detached(Path(a['root']), a['run'], a['res'], a['cmd'], a['entry'], Path(a['log']), "
            "dict(__import__('os').environ))")
    res = {"check": "resume_same_job", "candidate_sha": git(repo.root, "rev-parse", "HEAD").strip(), "command": check}
    log = repo.root / ".maestro" / "runs" / run_id / "validations" / "c-test"
    log.mkdir(parents=True)
    arg = json.dumps({"root": str(repo.root), "run": run_id, "res": res, "cmd": check, "entry": entry, "log": str(log)})
    child = subprocess.Popen([sys.executable, "-c", code, arg], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    deadline = time.time() + 20
    while not list(log.glob("*/pgid")) and time.time() < deadline:
        time.sleep(0.05)
    assert list(log.glob("*/pgid")), "the detached check never started"
    child.send_signal(signal.SIGKILL)
    child.wait()
    return res, log


def test_a_restarted_drive_reattaches_to_a_running_check(repo, tmp_path):
    counter, check = counted(tmp_path, seconds=2)
    entry = {"command": check, "detached": True, "outputs": True}
    run_id, _ = single(repo, {})
    res, log = _start_in_child(repo, run_id, check, entry)
    rec = reviews._run_detached(repo.root, run_id, res, check, entry, log, dict(os.environ))
    assert rec["status"] == "passed" and rec["metrics"] == {"m": 1}
    assert counter.read_text() == "x\n"                     # ran once: the second drive waited for it


def test_a_check_that_finished_while_no_drive_ran_is_read(repo, tmp_path):
    counter, check = counted(tmp_path, seconds=0.5)
    entry = {"command": check, "detached": True, "outputs": True}
    run_id, _ = single(repo, {})
    res, log = _start_in_child(repo, run_id, check, entry)
    deadline = time.time() + 20
    while not list(log.glob("*/exit.json")) and time.time() < deadline:
        time.sleep(0.05)
    rec = reviews._run_detached(repo.root, run_id, res, check, entry, log, dict(os.environ))
    assert rec["status"] == "passed" and counter.read_text() == "x\n"
    again = reviews._run_detached(repo.root, run_id, res, check, entry, log, dict(os.environ))
    assert again["status"] == "passed" and counter.read_text() == "x\nx\n"   # read once: a new validation reruns


def test_a_check_killed_while_no_drive_ran_starts_again(repo, tmp_path):
    counter, check = counted(tmp_path, seconds=30)
    entry = {"command": check, "detached": True, "outputs": True, "timeout_seconds": 3}
    run_id, _ = single(repo, {})
    res, log = _start_in_child(repo, run_id, check, entry)
    (rec_file,) = log.glob("*/pgid")
    os.killpg(json.loads(rec_file.read_text())["pgid"], signal.SIGKILL)
    deadline = time.time() + 20  # until the orphaned leader is reaped (ps may list it for a moment)
    while adapter_base.record_state(rec_file) == "alive" and time.time() < deadline:
        time.sleep(0.05)
    rec = reviews._run_detached(repo.root, run_id, res, check, entry, log, dict(os.environ))
    assert rec["reason"] == "timeout" and counter.read_text() == "x\nx\n"   # a fresh start, then its own timeout


def test_a_detached_timeout_kills_the_group_and_keeps_the_log(repo, tmp_path):
    counter, check = counted(tmp_path, seconds=60)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=check,
                          extra_checks=DETACHED + "timeout_seconds = 2\n")
    drive(repo, run_id)
    c = results(conn, run_id)[0][0]
    assert c["status"] == "failed" and c["reason"] == "timeout" and "metrics" not in c
    assert b"started" in (repo.root / ".maestro" / "runs" / run_id / c["log"]).read_bytes()
    out = subprocess.run(["pgrep", "-f", "time.sleep(60)"], capture_output=True, text=True).stdout
    assert not out.strip() and not worktrees(repo)


def test_cancel_kills_a_running_detached_check(repo, tmp_path):
    counter, check = counted(tmp_path, seconds=60)
    entry = {"command": check, "detached": True, "outputs": True}
    run_id, _ = single(repo, {})
    _, log = _start_in_child(repo, run_id, check, entry)
    (rec_file,) = log.glob("*/pgid")
    assert adapter_base.record_state(rec_file) == "alive"
    pgid = json.loads(rec_file.read_text())["pgid"]
    assert repo.flow("cancel", run_id)["detached_checks_killed"] == 1
    time.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)


# --- compute budget ------------------------------------------------------------------------------------------

def _approve(repo, conn, out, run_id):
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    opt = next(o["id"] for o in json.loads(q["options"]) if o.get("template") == "approve_compute")
    assert answer(repo, conn, run_id, q["question_id"], {"choice": opt})["outcome"] == "applied"


def test_a_check_over_the_budget_waits_for_approval(repo, tmp_path):
    counter, check = counted(tmp_path)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=check,
                          extra_checks="outputs = true\ntimeout_seconds = 120\n",
                          extra_config="\n[compute]\nbudget_seconds = 60\n")
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "compute_budget_exceeded"
    c = results(conn, run_id)[0][0]
    assert c["reason"] == "compute_budget" and c["cost_seconds"] == 120 and not counter.exists()   # never ran
    _approve(repo, conn, out, run_id)
    assert drive(repo, run_id)["state"] == "done" and counter.read_text() == "x\n"


def test_reproduce_runs_count_against_the_budget(repo, tmp_path):
    counter, check = counted(tmp_path)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=check,
                          extra_checks="outputs = true\ntimeout_seconds = 40\nreproduce = {runs = 2}\n",
                          extra_config="\n[compute]\nbudget_seconds = 60\n")
    assert drive(repo, run_id)["outcome"]["parked"] == "compute_budget_exceeded"


def test_mode_c_approval_runs_the_task_check(repo, tmp_path):
    counter, check = counted(tmp_path)
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": "A = 1\n"}},
                                  "codex_lead#1": {"write": {"src/b/b.py": "B = 1\n"}}}, check=check)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('[checks.resume_same_job]\n', '[checks.resume_same_job]\noutputs = true\n')
                   + "\n[compute]\nbudget_seconds = 60\n")
    out = drive_mod.drive(repo.root, conn, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "compute_budget_exceeded", out
    _approve(repo, conn, out, run_id)
    assert drive_mod.drive(repo.root, conn, run_id)["state"] == "done"


@pytest.mark.parametrize("table", ["[compute]\nbudget_seconds = 0\n", "[compute]\nbudget_seconds = true\n",
                                   "[compute]\nother = 1\n", "compute = 5\n"])
def test_a_bad_compute_table_is_refused(tmp_path, table):
    (tmp_path / "orchestration").mkdir()
    (tmp_path / "orchestration" / "config.toml").write_text(table)
    with pytest.raises(MaestroError) as e:
        reviews.compute_budget(tmp_path)
    assert e.value.code == "invalid_config"


def test_detached_must_be_a_boolean(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}},
                          extra_checks='detached = "yes"\n')
    drive(repo, run_id)
    assert results(conn, run_id)[0][0]["reason"] == "detached must be true or false"
