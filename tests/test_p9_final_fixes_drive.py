"""Regression tests for the P9 final review round: one drive per run, the reservation inside
lead_implement, the pinned plan version, blockers read at the point of use, metrics and workers.
Fake adapters only; no model is ever called."""

import fcntl
import json
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import MaestroError, drive, integration, metrics, questions, review_routing, reviews, store
from maestro.cli import submit
from maestro.examples.demo import prepare


def _calls(conn, run_id, role=None):
    sql = "SELECT COUNT(*) FROM invocations WHERE run_id=? AND method='implement'" + (" AND role=?" if role else "")
    return conn.execute(sql, (run_id, role) if role else (run_id,)).fetchone()[0]


def _scenario(p, **steps):
    path = p.root / "orchestration" / "fake-scenario.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | steps))


def _plan2(p):
    inputs = p.state_dir / "demo-inputs"
    plan2 = json.loads((inputs / "plan.json").read_text()) | {"plan_version": 2, "routing_ref": "routing-v2.json",
                                                              "review_policy_ref": "review-policy-v2.json"}
    (inputs / "plan2.json").write_text(json.dumps(plan2))
    return str(inputs / "brief.json"), str(inputs / "plan2.json")


def _during_lead_call(monkeypatch, action):
    """Run `action()` once, while the first lead call is in progress."""
    real, done = reviews._invoke, []

    def wrapper(*a, **k):
        out = real(*a, **k)
        if not done:
            done.append(1)
            action()
        return out
    monkeypatch.setattr(reviews, "_invoke", wrapper)


# --- one drive per run; the reservation lives in lead_implement --------------------------------------

def test_a_second_drive_is_refused_at_once(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    with open(reviews._run_dir(p.root, run_id) / "drive.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(MaestroError) as e:
            drive.drive(p.root, p.conn, run_id)
    assert e.value.code == "drive_busy" and _calls(p.conn, run_id) == 0


def test_a_direct_lead_call_is_never_repeated_by_drive(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    assert drive.drive(p.root, p.conn, run_id)["state"] == "done"
    assert _calls(p.conn, run_id) == 2                                  # slot 1 direct, slot 2 after F-01
    with pytest.raises(MaestroError) as e:                              # and a direct repeat is refused too
        reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    assert e.value.code == "invalid_state"


def test_a_lead_call_without_its_reservation_row_still_counts(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    p.conn.execute("DELETE FROM lead_calls")                            # as in a database from before reservations
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    assert e.value.code == "lead_not_owed" and _calls(p.conn, run_id) == 1


def test_a_retry_never_follows_a_successful_call(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    real, hit = reviews.commit_exact, []

    def commit_fails_once(*a, **k):  # the provider call succeeded; its commit did not land
        if not hit:
            hit.append(1)
            raise MaestroError("simulated", code="git_error")
        return real(*a, **k)
    monkeypatch.setattr(reviews, "commit_exact", commit_fails_once)
    drive.drive(p.root, p.conn, run_id)
    out = drive.drive(p.root, p.conn, run_id, retry_failed_lead=True)
    assert out["outcome"]["stopped"] == "lead_not_committed" and _calls(p.conn, run_id) == 1


def test_a_cancelled_run_never_starts_a_lead_call(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    real = reviews.prompts.lead

    def cancel_meanwhile(*a, **k):  # after lead_implement's state check, before the reservation
        other = store.connect(p.root / ".maestro")
        with store.tx(other):
            store.apply_transition(other, run_id, "cancel", {"by": "test"})
        return real(*a, **k)
    monkeypatch.setattr(reviews.prompts, "lead", cancel_meanwhile)
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    assert e.value.code == "invalid_state" and _calls(p.conn, run_id) == 0


# --- plan version pinned; blockers read where they are used --------------------------------------------

def test_a_plan_change_mid_pass_stops_the_drive_without_mixing_versions(tmp_path, monkeypatch):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    from maestro.cli import Project  # another client resubmits: its own connection (mode C calls run in threads)
    _during_lead_call(monkeypatch, lambda: submit(Project(p.root), run_id, *_plan2(p)))
    out = drive.drive(p.root, p.conn, run_id)
    assert out["outcome"]["stopped"] == "plan_changed"
    # T-1 and T-2 run at the same time (P1-1): both were reserved under v1; nothing started under v2 in this pass
    assert {r[0] for r in p.conn.execute("SELECT plan_version FROM lead_calls WHERE run_id=?", (run_id,))} == {1}
    assert not p.conn.execute("SELECT 1 FROM ready_records WHERE run_id=?", (run_id,)).fetchone()


def test_a_question_answered_mid_pass_never_skips_the_task(tmp_path, monkeypatch):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    q = questions.ask(p.root, p.conn, run_id, {"asker": "codex_lead", "issue": "format", "text": "which format?",
                                               "blocked_tasks": [{"task_id": "T-2", "resume_point": "implementing"}]})
    _during_lead_call(monkeypatch, lambda: p.conn.execute(  # answered while T-1's lead call runs
        "UPDATE questions SET state='answered' WHERE run_id=? AND question_id=?", (run_id, q["question_id"])))
    out = drive.drive(p.root, p.conn, run_id)
    assert out["state"] == "done", out["outcome"]
    assert _calls(p.conn, run_id, "codex_lead") == 1


def test_ready_refuses_a_task_with_an_open_question(tmp_path):
    p, run_id = prepare("parallel", str(tmp_path / "d"))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    questions.ask(p.root, p.conn, run_id, {"asker": "claude_lead", "issue": "x", "text": "which?",
                                           "blocked_tasks": [{"task_id": "T-1", "resume_point": "implementing"}]})
    with pytest.raises(MaestroError) as e:
        integration.ready(p.root, p.conn, run_id, "T-1")
    assert e.value.code == "waiting_for_question" and reviews.latest_candidate(p.conn, run_id, 1, "T-1") is None


# --- metrics --------------------------------------------------------------------------------------------

def _clean_round_one(p):
    _scenario(p, **{"codex_reviewer#1": {"findings": []}})


def test_a_round_missing_a_required_phase_is_not_complete(tmp_path, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _clean_round_one(p)
    assert drive.drive(p.root, p.conn, run_id)["state"] == "done"
    real = review_routing.required_slots
    monkeypatch.setattr(review_routing, "required_slots", lambda plan: [  # the policy also requires a reveal
        {**s, "phases": ["initial", "reveal"]} for s in real(plan)])
    t1 = metrics.compute(p.root, p.conn, run_id)["first_pass_rate"]["tasks"]["T-1"]
    assert t1["value"] is None and "did not finish" in t1["reason"]


def test_first_pass_uses_the_validation_under_the_same_plan(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    _clean_round_one(p)
    cfg = p.root / "orchestration" / "config.toml"
    good = cfg.read_text()
    cfg.write_text(good.replace('command = [', 'command = ["' + sys.executable + '", "-c", "raise SystemExit(1)"]\n'
                                                '# was: [', 1))
    reviews.lead_implement(p.root, p.conn, run_id, "T-1")
    assert reviews.request_review(p.root, p.conn, run_id)["state"] == "implementing"   # v1: checks fail on A
    cfg.write_text(good)
    submit(p, run_id, *_plan2(p))
    reviews.start_task(p.root, p.conn, run_id, "T-1")
    req = reviews.request_review(p.root, p.conn, run_id)                               # v2: the same commit A
    while reviews.wait(p.root, p.conn, run_id, req["job_id"])["state"] != "done":
        pass
    assert metrics.compute(p.root, p.conn, run_id)["first_pass_rate"]["tasks"]["T-1"]["value"] is True


def test_rework_counts_new_commits_not_resubmissions(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    assert drive.drive(p.root, p.conn, run_id, max_rounds=1)["state"] == "implementing"  # F-01 answered
    req = reviews.request_review(p.root, p.conn, run_id)               # the same HEAD reviewed again
    while reviews.wait(p.root, p.conn, run_id, req["job_id"])["state"] != "done":
        pass
    rw = metrics.compute(p.root, p.conn, run_id)["rework_rate"]
    assert (rw["value"], rw["numerator"]) == (0.0, 0)


def test_a_newer_document_with_the_same_seq_is_kept(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    path = metrics.path(p.root, run_id)
    doc = metrics.compute(p.root, p.conn, run_id)  # same events, but the disk copy saw more invocation rows
    newer = json.dumps({**doc, "invocation_fingerprint": {"rows": 5, "finished": 5, "sha256": "x"}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(newer)
    metrics.write(p.root, p.conn, run_id)
    assert path.read_text() == newer


def test_a_malformed_metrics_document_never_breaks_a_transition(tmp_path):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    path = metrics.path(p.root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"last_event_seq": "42"}')
    with store.tx(p.conn):
        store.apply_transition(p.conn, run_id, "cancel", {"by": "test"})
    assert json.loads(path.read_text())["state"] == "cancelled"


# --- workers ---------------------------------------------------------------------------------------------

def test_isolated_workers_get_the_parents_import_path_but_never_the_project(tmp_path, monkeypatch):
    user_site, project = tmp_path / "usersite", tmp_path / "proj"
    (user_site / "p9_user_dep").mkdir(parents=True)
    (user_site / "p9_user_dep" / "__init__.py").write_text("OK = 1\n")
    (project / "maestro").mkdir(parents=True)
    (project / "maestro" / "__init__.py").write_text("raise SystemExit('shadowed')\n")
    monkeypatch.setattr(sys, "path", [str(project), str(user_site), *sys.path])
    paths = reviews.worker_paths(project)
    assert str(user_site) in paths and str(project) not in paths
    code = reviews.WORKER_BOOT + "import p9_user_dep, maestro.cli; print(maestro.cli.__file__)"
    out = subprocess.run([sys.executable, "-I", "-c", code, json.dumps(paths)], cwd=project, capture_output=True,
                         text=True)
    assert out.returncode == 0, out.stderr                              # user-site deps found under -I
    assert not Path(out.stdout.strip()).resolve().is_relative_to(project.resolve())   # never the project's
