"""Regression tests for the final P7 review (20 findings). Each failed on 9e51931.
Fake adapters, stub CLIs and local /bin tools only: no real CLI or model is called."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from maestro import MaestroError, integration, reviews, sandbox, store, workspace
from maestro.adapters import Budget, FINDINGS_SCHEMA, codex
from maestro.adapters import base as adapter_base
from maestro.adapters.base import new_result, run_cli

from conftest import git
from fixtures.p4_ctx.helpers import make_candidate, make_run
from test_p7_parallel import A1, A2, B1, commit_in, conn_of, delegation, drive, implement, ready, setup_c, \
    spawned, state, wt  # noqa: F401  (fixture)
from test_p7_review_fixes import ab_run, c_ready, resubmit, respond_all, run_dir
from test_p7_review_routing import INDEP, submit
from test_packets import build
from test_review_loop import V1, setup_run
from test_sandbox import CFG, codex_out, packets, shim, stub  # noqa: F401  (fixtures)


def review_calls(conn, role=None):
    q = "SELECT COUNT(*) FROM invocations WHERE method='review'" + (" AND role=?" if role else "")
    return conn.execute(q, (role,) if role else ()).fetchone()[0]


# --- sandbox.py:72: packet dirs are denied wherever they live -----------------------------------

seatbelt = pytest.mark.skipif(sandbox.problem() is not None, reason=str(sandbox.problem()))


@seatbelt
def test_f01_a_packet_under_another_temp_parent_is_denied(tmp_path, packets):
    own, _ = packets
    other = tmp_path / "elsewhere" / f"{sandbox.PACKET_PREFIX}r-x-j-y-zz"
    other.mkdir(parents=True)
    (other / "findings.json").write_text("CANARY-OTHER-PARENT\n")
    wrap = sandbox.wrapper(sandbox.Spec(deny=(str(tmp_path / "proj"),), packet=str(own)), tmp_path / "attempt")
    out = subprocess.run([*wrap, "/bin/cat", str(other / "findings.json")], capture_output=True, text=True)
    assert out.returncode != 0 and "CANARY" not in out.stdout
    assert subprocess.run([*wrap, "/bin/cat", str(own / "task.md")], capture_output=True, text=True).returncode == 0


# --- reviews.py:472, 477: a job runs only as created --------------------------------------------

def test_f02_a_queued_job_of_a_superseded_plan_never_invokes(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    resubmit(repo, run_id)
    reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    assert review_calls(conn) == 0 and reviews.job(conn, run_id, job_id)["failure"] == "superseded"


def test_f02_a_queued_job_of_a_cancelled_run_never_invokes(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    assert repo.flow("cancel", run_id)["ok"]
    reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    assert review_calls(conn) == 0


def test_f03_a_changed_role_on_a_queued_job_is_refused(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])                       # claude leads, codex reviews
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    conn.execute("UPDATE review_jobs SET role='claude_reviewer' WHERE job_id=?", (job_id,))
    try:
        reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    except MaestroError:
        pass
    assert review_calls(conn, "claude_reviewer") == 0 and reviews.job(conn, run_id, job_id)["state"] == "failed"


# --- integration.py:452: changed checks get their own integration record ------------------------

def test_f04_changed_checks_with_the_same_integration_commit_are_recoverable(repo, spawned, monkeypatch):
    run_id, conn = c_ready(repo)
    real = reviews._checkout
    monkeypatch.setattr(reviews, "_checkout", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        reviews.request_review(repo.root, conn, run_id)       # the record (checks A) is frozen
    monkeypatch.setattr(reviews, "_checkout", real)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('"pass"]', '"pass", "x"]'))
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    assert reviews.request_review(repo.root, conn, run_id)["state"] == "reviewing"


# --- integration.py:324: a rebuild keeps the integrator's additions -----------------------------

def test_f05_a_rebuild_carries_the_integrators_additions_forward(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}, "codex_lead": {"write": {"src/b/y.py": B1}}},
                           glue=["tests/integration/"])
    implement(repo, conn, run_id, "T-1", "T-2")
    t1 = wt(repo, run_id, "T-1")
    c1 = git(t1, "rev-parse", "HEAD").strip()
    commit_in(t1, "src/a/x.py", A2)
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    assert reviews.request_review(repo.root, conn, run_id)["integration_prepared"]
    iwt = wt(repo, run_id, "integration")
    (iwt / "tests" / "integration").mkdir(parents=True)
    (iwt / "tests" / "integration" / "test_glue.py").write_text("x = 1\n")
    git(t1, "reset", "-q", "--hard", c1)
    ready(repo, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)                # rebuilds from base
    assert (iwt / "tests" / "integration" / "test_glue.py").read_text() == "x = 1\n"
    assert (iwt / "src" / "a" / "x.py").read_text() == A1 and not workspace.uncommitted(iwt)
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing"


# --- integration.py:650, 652, 612: worker evidence ----------------------------------------------

def test_f06_a_fast_forwarded_worker_commit_is_held_without_reflogs_enabled(repo, spawned):
    git(repo.root, "config", "core.logAllRefUpdates", "false")
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    w1 = wt(repo, run_id, "W-1")
    commit_in(w1, "src/a/x.py", "outside W-1\n")
    git(wt(repo, run_id, "T-1"), "merge", "-q", "--ff-only", f"maestro/{run_id}/W-1")
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held"


def test_f06_the_parents_own_commit_synced_into_a_worker_is_not_the_workers(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    t1 = wt(repo, run_id, "T-1")
    commit_in(t1, "src/a/x.py", A2)                                            # the lead's own work...
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"               # ...recorded as the lead's
    git(wt(repo, run_id, "W-1"), "merge", "-q", "--ff-only", f"maestro/{run_id}/T-1")   # the worker syncs
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"


def test_f06_redelegating_under_the_current_plan_clears_a_superseded_workers_commit(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    commit_in(wt(repo, run_id, "W-1"), "src/a/tests/t.py", "x = 1\n")           # in scope, never checked
    c = git(wt(repo, run_id, "W-1"), "rev-parse", "HEAD").strip()
    t1 = wt(repo, run_id, "T-1")
    before = git(t1, "rev-parse", "HEAD").strip()
    git(t1, "merge", "-q", "--no-edit", f"maestro/{run_id}/W-1")
    resubmit(repo, run_id)
    reviews.start_task(repo.root, conn, run_id, "T-1")
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_superseded"
    # the documented recovery: rewind, re-delegate under v2, bring the commit in, pass worker_check, merge
    git(t1, "reset", "-q", "--hard", before)
    integration.delegate(repo.root, conn, run_id, delegation("W-2", "T-1", ["src/a/tests/"]))
    w2 = wt(repo, run_id, "W-2")
    git(w2, "merge", "-q", "--no-edit", c)
    assert integration.worker_check(repo.root, conn, run_id, "W-2")["ok"]
    git(t1, "merge", "-q", "--no-edit", f"maestro/{run_id}/W-2")
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"


# --- reviews.py:1028, 666: single-lead completion and the frozen diff ------------------------------

def test_f07_single_lead_completion_needs_the_reviewed_branch_tip(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    drive(repo, run_id)
    commit_in(wt(repo, run_id, "T-1"), "src/resume.py", "# moved on\n")
    assert respond_all(repo, conn, run_id)["state"] == "implementing"


def test_f07_single_lead_completion_needs_the_validated_checks(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    drive(repo, run_id)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('"pass"]', '"pass", "x"]'))
    assert respond_all(repo, conn, run_id)["state"] == "implementing"


def test_f09_a_replaced_frozen_diff_never_enters_a_packet(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    real = reviews._run_checks

    def run_checks(root, rid, cand, *a, **kw):
        diff = next((run_dir(repo, run_id) / "tasks" / "T-1" / "candidates").rglob("change.diff"))
        diff.write_text(diff.read_text() + "+TAMPERED\n")
        return real(root, rid, cand, *a, **kw)

    monkeypatch.setattr(reviews, "_run_checks", run_checks)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "artifact_missing" and state(conn, run_id) != "reviewing"


# --- reviews.py:852: concurrent validations of one candidate --------------------------------------

def test_f08_a_concurrent_failing_validation_of_the_same_candidate_never_strands_the_run(repo, spawned, monkeypatch,
                                                                                          tmp_path):
    mark = tmp_path / "fail-now"
    check = [sys.executable, "-c", f"import os, sys; sys.exit(os.path.exists({str(mark)!r}))"]
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}}, check=check)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    real, other = reviews._slot_packet, []

    def slot_packet(*a, **kw):  # A passed its checks; B validates the same candidate meanwhile, and fails
        if not other:
            mark.write_text("x")
            other.append(reviews.request_review(repo.root, conn_of(repo), run_id))
            mark.unlink()
        return real(*a, **kw)

    monkeypatch.setattr(reviews, "_slot_packet", slot_packet)
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing" and other[0]["state"] == "validating" and other[0]["validation"] == "in_progress"
    drive(repo, run_id)
    assert respond_all(repo, conn, run_id)["state"] == "done"


# --- packets.py:116: diff names from git, not from the text -----------------------------------------

def test_f10_a_secret_file_name_with_a_space_blocks_the_packet(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    cand = make_candidate(tmp_path)
    cand["diff"] += "diff --git a/src/a secret.pem b/src/a secret.pem\n+++ b/src/a secret.pem\n+HARMLESS-MARKER\n"
    cand["paths"].append("src/a secret.pem")
    out = build(repo, conn, run_id, "L1", candidate=cand)
    assert out["status"] == "blocked" and out["secrets"][0]["path"] == "src/a secret.pem"


def test_f10_content_that_looks_like_a_diff_header_does_not_block(repo, tmp_path):
    run_id, conn, _ = make_run(repo)
    cand = make_candidate(tmp_path)
    cand["diff"] += "+++ b/.env\n"                                       # an added line, not a file header
    assert build(repo, conn, run_id, "L1", candidate=cand)["status"] == "ready"


# --- codex.py:129: CODEX_HOME never inside a denied path ------------------------------------------

def test_f11_codex_home_is_in_the_system_temp_dir_even_when_tmpdir_is_denied(stub, shim, monkeypatch):
    denied = stub.tmp / "proj"
    (denied / "tmp").mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(denied / "tmp"))      # TMPDIR inside the project
    spec = sandbox.Spec(deny=(str(denied),), packet=str(stub.packet))
    stub.play(codex_out('{"findings": []}'))
    res = codex.review(stub.packet, FINDINGS_SCHEMA, CFG["codex"], Budget(30), prompt="P", out_dir=stub.out,
                       job_id="J-1", sandbox=spec)
    home = os.path.realpath(stub.record["env"]["CODEX_HOME"])
    assert res.ok and not home.startswith(os.path.realpath(denied))
    monkeypatch.setattr(codex, "_home_parent", lambda: str(denied / "tmp"))   # the system temp itself denied
    res = codex.review(stub.packet, FINDINGS_SCHEMA, CFG["codex"], Budget(30), prompt="P", out_dir=stub.out,
                       job_id="J-2", sandbox=spec)
    assert res.failure == "isolation_unavailable"


# --- base.py:184: the group record exists before any CLI code runs ----------------------------------

def test_f12_no_leader_start_time_means_the_cli_never_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter_base, "_ps", lambda: str(tmp_path / "no-ps"), raising=False)
    ran = tmp_path / "ran"
    res = new_result("x", {"role": "r"}, "j", "A-1", tmp_path)
    run_cli(res, sys.executable, ["-c", f"open({str(ran)!r}, 'w').write('x')", "P"], "P", 2, tmp_path, {}, 30,
            tmp_path / "out")
    assert res.failure == "launch_failed" and not ran.exists()


def test_f12_restart_waits_while_an_unrecorded_attempt_may_still_run(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    reviews._start_invocation(conn, run_id, job_id, "review", "codex_reviewer", "codex")   # spawned, no record
    conn.execute("UPDATE review_jobs SET state='interrupted' WHERE job_id=?", (job_id,))
    with pytest.raises(MaestroError) as e:
        reviews.resume(repo.root, conn, run_id, restart=True)
    assert e.value.code == "attempt_state_unknown" and reviews.job(conn, run_id, job_id)["state"] == "interrupted"


# --- review_routing.py:128: duplicates inside inline merge sources ---------------------------------

def test_f15_a_duplicate_key_inside_an_inline_merge_source_is_refused(repo):
    policy = """schema_version: 1
default_class: routine
classes:
  routine:
    min_slots: [{mode: independent, phases: [initial]}]
    isolation: materialized_packet
    reveal: after_all_initial
  security:
    min_slots: [{mode: independent, phases: [initial]}, {mode: blind, phases: [initial]}]
    isolation: materialized_packet
    reveal: after_all_initial
<<: {rules: [{paths: [src/], class: security}], rules: []}
"""
    _, out = submit(repo, [INDEP], policy)
    assert out["error"]["code"] == "invalid_review_policy" and "duplicate" in out["error"]["message"]


# --- workspace.py:88: a removed task worktree can be recreated ---------------------------------------

def test_f16_a_removed_task_worktree_is_recreated_on_its_branch(repo, spawned):
    run_id, conn = c_ready(repo)
    t2 = wt(repo, run_id, "T-2")
    tip = git(t2, "rev-parse", "HEAD").strip()
    git(repo.root, "worktree", "remove", "--force", str(t2))
    run = store.get_run(conn, run_id)
    out = workspace.create_worktree(repo.root, run_id, "T-2", run["base_sha"])
    assert git(Path(out["path"]), "rev-parse", "HEAD").strip() == tip


# --- reviews.py:1101: restart sweeps every non-live job's packets ------------------------------------

def test_f17_restart_sweeps_a_done_jobs_leftover_packet(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    left = Path(tempfile.mkdtemp(prefix=f"{sandbox.PACKET_PREFIX}{run_id}-{job_id}-", dir=sandbox.system_tmp()))
    reviews.run_job(repo.root, conn_of(repo), run_id, job_id)       # done; the leftover is from a killed attempt
    reviews.resume(repo.root, conn, run_id, restart=True)
    assert not left.exists()


# --- codex.py:95: only the last turn counts ----------------------------------------------------------

def test_f19_an_incomplete_last_turn_is_a_failure_even_after_a_completed_one(tmp_path):
    res = new_result("codex", {"role": "codex_reviewer"}, "j", None, tmp_path)
    stream = codex_out('{"findings": []}') + json.dumps({"type": "turn.started"}) + "\n"
    assert codex._parse(res, stream) is None and res.failure == "aborted"


# --- workspace.py:42: exact paths ----------------------------------------------------------------------

def test_f20_a_differently_normalised_name_is_not_in_scope_but_flagged():
    nfd, nfc = "src/é.py", "src/é.py"
    assert not workspace.in_scope(nfd, [nfc]) and workspace.case_collision(nfd, [nfc])
    assert workspace.in_scope(nfc, [nfc])
