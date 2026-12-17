"""Regression tests for the P9 Codex review findings on drive, review workers, metrics and the demo.
Fake adapters only; no model is ever called."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from maestro import MaestroError, drive, integration, metrics, questions, reviews, store
from maestro.cli import ready as cli_ready, submit
from maestro.examples.demo import demo, prepare


def _calls(conn, run_id, method="implement"):
    return conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND method=?", (run_id, method)).fetchone()[0]


def _scenario(p, **steps):
    path = p.root / "orchestration" / "fake-scenario.json"
    doc = json.loads(path.read_text())
    doc.update(steps)
    path.write_text(json.dumps(doc))


def _fail_once(monkeypatch, obj, name, code="simulated"):
    real, hit = getattr(obj, name), []

    def wrapper(*a, **k):
        if not hit:
            hit.append(1)
            raise MaestroError("simulated stop", code=code)
        return real(*a, **k)
    monkeypatch.setattr(obj, name, wrapper)


# --- drive ------------------------------------------------------------------------------------------

def test_concurrent_drives_reserve_one_lead_call(tmp_path, monkeypatch):
    """Two drives of one run: the second is refused (drive_busy) while the first holds the run."""
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    real, inside, release = reviews._invoke, threading.Event(), threading.Event()

    def slow(*a, **k):  # the first drive is inside its lead call
        inside.set()
        release.wait(30)
        return real(*a, **k)
    monkeypatch.setattr(reviews, "_invoke", slow)
    monkeypatch.setattr(reviews, "request_review", lambda *a: (_ for _ in ()).throw(MaestroError("stop", code="stop")))
    outs = {}

    def run():
        outs["a"] = drive.drive(p.root, store.connect(p.root / ".maestro"), run_id)["outcome"]["stopped"]
    t = threading.Thread(target=run)
    t.start()
    assert inside.wait(30)
    with pytest.raises(MaestroError) as e:
        drive.drive(p.root, store.connect(p.root / ".maestro"), run_id)
    release.set()
    t.join(60)
    assert e.value.code == "drive_busy" and outs["a"] == "stop" and _calls(p.conn, run_id) == 1


def test_a_lead_call_whose_commit_never_landed_is_not_credited(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _fail_once(monkeypatch, reviews, "commit_exact", code="git_error")   # the call succeeded, the commit did not
    assert drive.drive(p.root, p.conn, run_id)["outcome"]["stopped"] == "git_error"
    out = drive.drive(p.root, p.conn, run_id)          # a call that succeeded is never made again, even on retry
    assert out["outcome"]["stopped"] == "lead_not_committed" and _calls(p.conn, run_id) == 1
    assert drive.drive(p.root, p.conn, run_id, retry_failed_lead=True)["outcome"]["stopped"] == "lead_not_committed"
    assert _calls(p.conn, run_id) == 1


def test_a_lead_call_started_under_an_old_plan_is_not_credited_to_the_new_one(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    inputs = p.state_dir / "demo-inputs"
    plan2 = json.loads((inputs / "plan.json").read_text()) | {"plan_version": 2, "routing_ref": "routing-v2.json",
                                                              "review_policy_ref": "review-policy-v2.json"}
    (inputs / "plan2.json").write_text(json.dumps(plan2))
    real = reviews._invoke

    def slow(*a, **k):  # plan v2 is submitted while the v1 lead call is still running
        out = real(*a, **k)
        if store.get_run(p.conn, run_id)["plan_version"] == 1:
            submit(p, run_id, str(inputs / "brief.json"), str(inputs / "plan2.json"))
        return out
    monkeypatch.setattr(reviews, "_invoke", slow)
    drive.drive(p.root, p.conn, run_id)
    drive.drive(p.root, p.conn, run_id)
    assert _calls(p.conn, run_id) >= 2                                  # v2 got its own lead call
    v2 = [json.loads(r[0]) for r in p.conn.execute(
        "SELECT payload FROM events WHERE run_id=? AND type='lead_committed'", (run_id,))]
    assert [e["plan_version"] for e in v2][:2] == [1, 2]


def test_a_failed_lead_call_is_repeated_only_on_explicit_request(tmp_path, capsys, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _scenario(p, **{"claude_lead#1": {"failure": "timeout"}, "claude_lead#2": json.loads(
        (p.root / "orchestration" / "fake-scenario.json").read_text())["claude_lead#1"],
        "claude_lead#3": json.loads((p.root / "orchestration" / "fake-scenario.json").read_text())["claude_lead#2"]})
    for _ in range(2):
        out = drive.drive(p.root, p.conn, run_id)
        assert out["outcome"]["stopped"] == "lead_call_failed" and out["outcome"]["failure"] == "timeout"
        assert out["outcome"]["job_id"].startswith("lead-T-1-")
    assert _calls(p.conn, run_id) == 1                                  # never repeated by itself
    monkeypatch.chdir(p.root)
    from maestro.cli import main
    capsys.readouterr()
    assert main(["drive", run_id, "--retry-failed-lead"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "done"
    assert _calls(p.conn, run_id) == 3
    assert p.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='lead_retry_selected'",
                          (run_id,)).fetchone()[0] == 1


def test_mode_c_skips_a_task_blocked_by_a_question(tmp_path):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    q = questions.ask(p.root, p.conn, run_id, {"asker": "codex_lead", "issue": "format", "text": "which format?",
                                               "blocked_tasks": [{"task_id": "T-2", "resume_point": "implementing"}]})
    out = drive.drive(p.root, p.conn, run_id)
    assert out["outcome"]["stopped"] == "waiting_for_question" and out["outcome"]["questions"] == [q["question_id"]]
    roles = [r[0] for r in p.conn.execute("SELECT role FROM invocations WHERE run_id=? AND method='implement'", (run_id,))]
    assert roles == ["claude_lead"]                                     # T-1 progressed, T-2 untouched
    assert reviews.latest_candidate(p.conn, run_id, 1, "T-2") is None   # no candidate to make the answer stale
    assert not reviews.round_jobs(p.conn, run_id, 1)


def test_a_partially_answered_round_is_continued(tmp_path, monkeypatch):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    _fail_once(monkeypatch, drive, "_respond")
    assert drive.drive(p.root, p.conn, run_id)["state"] == "responding"
    j = next(j for j in reviews.round_jobs(p.conn, run_id, 1) if reviews._findings(p.conn, p.root, j))
    reviews.respond(p.root, p.conn, run_id, {"job_id": j["job_id"], "scope_id": j["scope_id"],
                                             "candidate_id": j["candidate_id"],
                                             "responses": [{"finding_id": "F-01", "status": "fixed",
                                                            "note": "fixed by hand"}]})
    out = drive.drive(p.root, p.conn, run_id)
    assert out["state"] == "done", out["outcome"]
    notes = {r["finding_id"]: r["note"] for (d,) in p.conn.execute(
        "SELECT doc FROM responses WHERE job_id=?", (j["job_id"],)) for r in json.loads(d)["responses"]}
    assert notes == {"F-01": "fixed by hand"}


# --- review workers -----------------------------------------------------------------------------------

def test_review_workers_cannot_be_shadowed_by_the_project(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    shadow = p.root / "maestro"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise SystemExit('shadowed runtime')\n")
    monkeypatch.setenv("PYTHONPATH", str(p.root))
    out = drive.drive(p.root, p.conn, run_id)
    assert out["state"] == "done", out["outcome"]


def test_a_dead_worker_child_is_detected_promptly():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:  # exited but not reaped: a zombie still answers kill(pid, 0)
        try:
            os.kill(proc.pid, 0)
        except ProcessLookupError:
            break
        if subprocess.run(["ps", "-o", "stat=", "-p", str(proc.pid)], capture_output=True, text=True).stdout.startswith("Z"):
            break
        time.sleep(0.05)
    assert reviews._alive(proc.pid) is False


# --- metrics --------------------------------------------------------------------------------------------

def _metrics(p, run_id):
    return metrics.compute(p.root, p.conn, run_id)


def test_a_failed_first_review_is_not_a_first_pass(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _scenario(p, **{"codex_reviewer#1": {"failure": "timeout"}})
    assert drive.drive(p.root, p.conn, run_id)["outcome"]["stopped"] == "review_job_failed"
    fp = _metrics(p, run_id)["first_pass_rate"]
    assert fp["value"] is None and fp["tasks"]["T-1"]["value"] is None and "did not finish" in fp["tasks"]["T-1"]["reason"]


def test_a_failed_rereview_never_confirms_a_fix(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _scenario(p, **{"codex_reviewer#2": {"failure": "timeout"}})
    assert drive.drive(p.root, p.conn, run_id)["outcome"]["stopped"] == "review_job_failed"
    c = _metrics(p, run_id)["review_effect"]["findings_confirmed_by_fix"]
    assert c["value"] == 0 and c["rereview_incomplete"] == 1


def test_first_pass_reviews_the_first_candidate_itself(tmp_path):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    integration.ready(p.root, p.conn, run_id, "T-1")                  # candidate A, validated
    wt = p.state_dir / "worktrees" / run_id / "T-1"
    (wt / "calc" / "stats.py").write_text((wt / "calc" / "stats.py").read_text() + "\n# b\n")
    subprocess.run(["git", "-C", str(wt), "commit", "-qam", "b"], check=True)
    integration.ready(p.root, p.conn, run_id, "T-1")                  # candidate B replaces it
    assert drive.drive(p.root, p.conn, run_id, max_rounds=1)["outcome"]["stopped"] == "max_rounds"
    t1 = _metrics(p, run_id)["first_pass_rate"]["tasks"]["T-1"]
    assert t1["value"] is None and "never reviewed" in t1["reason"]


def test_rework_needs_a_candidate_after_the_finding(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    cli_ready(p, run_id, "T-1")                                       # candidate A
    wt = p.state_dir / "worktrees" / run_id / "T-1"
    (wt / "calc" / "stats.py").write_text((wt / "calc" / "stats.py").read_text() + "\n# b\n")
    subprocess.run(["git", "-C", str(wt), "commit", "-qam", "b"], check=True)
    req = reviews.request_review(p.root, p.conn, run_id)              # candidate B, reviewed: F-01
    while reviews.wait(p.root, p.conn, run_id, req["job_id"])["state"] != "done":
        pass
    rw = _metrics(p, run_id)["rework_rate"]
    assert (rw["value"], rw["numerator"], rw["denominator"]) == (0.0, 0, 1)


def test_missing_durations_are_excluded_not_zero(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    with store.tx(p.conn):  # a killed lead's reservation: no result, no duration
        p.conn.execute("INSERT INTO invocations (run_id, job_id, attempt_id, method, role, adapter, created_at)"
                       " VALUES (?, 'lead-T-1-x', 'A-x', 'implement', 'claude_lead', 'fake', ?)", (run_id, store.now()))
    t = _metrics(p, run_id)["time"]["agent_time_sum_s"]
    assert t["value"] is None and t["reason"] and t["missing_calls"] == 1 and t["reported_calls"] == 0


def test_empty_or_non_numeric_token_dicts_are_not_reported_usage():
    u = metrics._usage([{"ok": True, "real": True, "usage": {"tokens": {}}},
                        {"ok": True, "real": True, "usage": {"tokens": {"tier": "standard"}}}])
    assert u["tokens"]["value"] is None and u["tokens"]["reported_calls"] == 0


def test_labels_follow_the_pinned_adapters_mode(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"), real=True)  # real-pinned, never called
    labels = _metrics(p, run_id)["labels"]
    assert labels["result"] == "real" and labels["real_calls"] == labels["fake_calls"] == 0


def test_an_older_metrics_document_never_replaces_a_newer_one(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    path = metrics.path(p.root, run_id)
    newer = json.dumps({"last_event_seq": 10 ** 9, "note": "newer",
                        "invocation_fingerprint": {"rows": 0, "finished": 0, "sha256": "x"}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(newer)
    metrics.write(p.root, p.conn, run_id)
    assert path.read_text() == newer


def test_metrics_are_published_at_the_transition(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    assert not metrics.path(p.root, run_id).exists()
    with store.tx(p.conn):  # any code path (a worker, `ask` parking the run, ...) goes through a transition
        store.apply_transition(p.conn, run_id, "decision_required", {"reason": "test"})
    assert json.loads(metrics.path(p.root, run_id).read_text())["state"] == "needs_decision"


# --- demo -----------------------------------------------------------------------------------------------

def test_demo_reports_the_pinned_adapters_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("MAESTRO_ADAPTERS", "fake")                    # overrides the requested real adapters
    out = demo("claude_lead", str(tmp_path / "d"), real=True)
    assert out["mode"] == "fake" and out["requested_mode"] == "real"


def test_demo_total_cost_is_null_when_no_call_reported_one(tmp_path):
    out = demo("claude_lead", str(tmp_path / "d"))
    c = out["total_cost_usd"]
    assert c["value"] is None and c["reason"] and c["reported_calls"] == 0 and c["total_calls"] == 4
