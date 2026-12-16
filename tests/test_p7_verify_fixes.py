"""Regression tests for the P7 fix verification review (partial items and 10 new findings).
Each test was written against HEAD 50fc7ad and failed there. Fake adapters, in-process workers."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from maestro import MaestroError, integration, packets, review_routing, reviews, store, workspace
from maestro.adapters import FakeAdapter
from maestro.adapters import base as adapter_base
from maestro.adapters.base import new_result, run_cli

from conftest import git
from test_p7_parallel import A1, A2, B1, commit_in, conn_of, delegation, drive, implement, ready, respond, \
    setup_c, spawned, state, wt  # noqa: F401  (fixture)
from test_p7_review_fixes import SEC_POLICY, ab_run, c_ready, plain_repo, resubmit, respond_all, run_dir
from test_p7_review_routing import BLIND, INDEP, finding, jobs_by, no_advance, submit
from test_review_loop import FINDING, V1, V2, setup_run


def initials_only(repo, run_id, monkeypatch):
    """Run the initial phase without starting the next one (monkeypatch.undo() would also undo the
    repo fixture's chdir/env, so restore `advance` explicitly)."""
    real = reviews.advance
    no_advance(monkeypatch)
    drive(repo, run_id)
    monkeypatch.setattr(reviews, "advance", real)


def tmp_packets():
    return {p.name for p in Path(tempfile.gettempdir()).glob("maestro-packet-*")}


# --- 2: the final reveal transaction re-reads the sealed bytes --------------------------------

def test_v02_a_sealed_initial_changed_during_packet_building_blocks_reveal(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    initials_only(repo, run_id, monkeypatch)
    r3 = run_dir(repo, run_id) / jobs_by(conn, run_id)[("R-3", "initial")]["result_ref"]
    real, fired = reviews._slot_packet, []

    def slot_packet(*a, **kw):  # R-3's initial is not in R-1's reveal packet
        if not fired:
            fired.append(1)
            r3.write_text(r3.read_text() + " ")
        return real(*a, **kw)

    monkeypatch.setattr(reviews, "_slot_packet", slot_packet)
    with pytest.raises(MaestroError) as e:
        reviews.advance(repo.root, conn, run_id, 1, 1)
    assert e.value.code == "artifact_missing" and ("R-1", "reveal") not in jobs_by(conn, run_id)


# --- 4: a job is bound to its packet ----------------------------------------------------------

def test_v04_a_reveal_job_pointed_at_an_initial_packet_never_passes(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [{"findings": [finding("F-01", "x")]}, {}, {"verdicts": []}], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    initials_only(repo, run_id, monkeypatch)
    reviews.advance(repo.root, conn, run_id, 1, 1)
    j = jobs_by(conn, run_id)
    conn.execute("UPDATE review_jobs SET packet_id=? WHERE job_id=?",
                 (j[("R-1", "initial")]["packet_id"], j[("R-1", "reveal")]["job_id"]))
    try:
        reviews.run_job(repo.root, conn_of(repo), run_id, j[("R-1", "reveal")]["job_id"])
    except MaestroError:
        pass
    rv = reviews.job(conn, run_id, j[("R-1", "reveal")]["job_id"])
    assert rv["state"] == "failed" and "packet" in rv["failure_detail"]


def test_v04_a_later_phase_without_sealed_inputs_is_refused():
    problem, _ = review_routing.check_verdicts({"items": []}, {"findings": [], "verdicts": []})
    assert problem and "no sealed" in problem


# --- 5: the packet-blocked branch is pinned too -----------------------------------------------

def test_v05_a_blocked_packet_of_an_old_plan_never_parks_the_new_plan(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    initials_only(repo, run_id, monkeypatch)
    real, fired = reviews._slot_packet, []

    def slot_packet(*a, **kw):  # the v1 scheduler pauses; v2 starts reviewing; v1 gets a blocked packet
        if fired:
            return real(*a, **kw)
        fired.append(1)
        other = conn_of(repo)
        resubmit(repo, run_id)
        reviews.lead_implement(repo.root, other, run_id, "T-1")
        assert reviews.request_review(repo.root, other, run_id)["state"] == "reviewing"
        return {"status": "blocked", "code": "x", "missing": [], "secrets": []}, "L2", "codex_reviewer", {}

    monkeypatch.setattr(reviews, "_slot_packet", slot_packet)
    reviews.schedule_phase(repo.root, conn, run_id, 1, 1, "reveal")
    assert state(conn, run_id) == "reviewing"


# --- 6: the round is computed inside the transaction; failure path pinned too ------------------

def test_v06_a_paused_request_never_joins_a_round_that_ran_meanwhile(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [{"findings": [FINDING]}], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    lead = wt(repo, run_id, "T-1")
    x = git(lead, "rev-parse", "HEAD").strip()
    real, fired = reviews._slot_packet, []

    def slot_packet(*a, **kw):  # A paused on X: B reviews Y in round 1, gets rework, then X is submitted again
        if fired:
            return real(*a, **kw)
        fired.append(1)
        other = conn_of(repo)
        commit_in(lead, "src/resume.py", V1)
        out = reviews.request_review(repo.root, other, run_id)
        reviews.run_job(repo.root, conn_of(repo), run_id, out["job_id"])
        assert respond(repo, other, run_id, reviews.job(other, run_id, out["job_id"]))["state"] == "implementing"
        git(lead, "reset", "-q", "--hard", x)
        run = store.get_run(other, run_id)
        frozen = workspace.freeze_candidate(repo.root, run_dir(repo, run_id), run_id, "T-1", run["base_sha"], lead,
                                            ["src/", "tests/"])
        with store.tx(other):
            reviews.record_candidate(other, run_id, 1, "T-1", run["base_sha"], frozen)
            store.apply_transition(other, run_id, "candidates_submitted", {"task_id": "T-1"})
        return real(*a, **kw)

    monkeypatch.setattr(reviews, "_slot_packet", slot_packet)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "version_conflict"
    assert [j["candidate_sha"] for j in conn.execute(
        "SELECT c.candidate_sha FROM review_jobs j JOIN candidates c USING (run_id, candidate_id) WHERE j.round=1")] \
        != [x]


def test_v06_a_failed_validation_of_a_superseded_candidate_never_resets_the_run(repo, spawned, monkeypatch):
    fails_on_x = [sys.executable, "-c", "import sys; sys.exit('continue' in open('src/resume.py').read())"]
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, check=fails_on_x)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    lead, real, fired = wt(repo, run_id, "T-1"), reviews._run_checks, []

    def run_checks(*a, **kw):  # while A checks X, B records the newer Y
        if not fired:
            fired.append(1)
            commit_in(lead, "src/resume.py", V1)
            other, run = conn_of(repo), store.get_run(conn, run_id)
            frozen = workspace.freeze_candidate(repo.root, run_dir(repo, run_id), run_id, "T-1", run["base_sha"],
                                                lead, ["src/", "tests/"])
            with store.tx(other):
                reviews.record_candidate(other, run_id, 1, "T-1", run["base_sha"], frozen)
        return real(*a, **kw)

    monkeypatch.setattr(reviews, "_run_checks", run_checks)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "version_conflict" and state(conn, run_id) == "validating"
    monkeypatch.setattr(reviews, "_run_checks", real)
    assert reviews.request_review(repo.root, conn, run_id)["state"] == "reviewing"


# --- 8: literal pathspecs -----------------------------------------------------------------------

def test_v08_a_filename_that_looks_like_pathspec_magic_is_compared_literally(repo, spawned):
    name = ":(literal)README.md"
    run_id, conn = c_ready(repo, glue=["tests/integration/"], b_paths=(name,),
                           scenario={"codex_lead": {"write": {name: "x"}}})
    assert reviews.request_review(repo.root, conn, run_id)["integration_prepared"]
    iwt = wt(repo, run_id, "integration")
    os.chmod(iwt / name, 0o755)
    subprocess.run(["git", "-C", str(iwt), "--literal-pathspecs", "add", "--", name], check=True)
    git(iwt, "commit", "-q", "-m", "exec bit")
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "integration_mismatch"


# --- 9, 10: evidence bound to its config; the reviewed branch tip -------------------------------

def test_v09_completion_needs_the_checks_config_the_integration_was_validated_under(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}, "codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-1", "T-2")
    cfg = repo.root / "orchestration" / "config.toml"
    a = cfg.read_text()
    b = a.replace('"pass"]', '"pass", "x"]')
    for text in (a, b):  # cache passing ready records under both configs
        cfg.write_text(text)
        ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    cfg.write_text(a)
    assert reviews.request_review(repo.root, conn, run_id)["state"] == "reviewing"     # validated under A
    drive(repo, run_id)
    cfg.write_text(b)
    assert respond_all(repo, conn, run_id)["state"] != "done"


def test_v10_completion_needs_the_integration_branch_tip_not_a_detached_head(repo, spawned):
    run_id, conn = c_ready(repo)
    out = reviews.request_review(repo.root, conn, run_id)
    iwt = wt(repo, run_id, "integration")
    git(iwt, "checkout", "-q", "--detach")
    other = reviews.latest_candidate(conn, run_id, 1, "T-1")["candidate_sha"]
    git(iwt, "update-ref", f"refs/heads/maestro/{run_id}/integration", other)
    assert git(iwt, "rev-parse", "HEAD").strip() == out["candidate_sha"]
    drive(repo, run_id)
    assert respond_all(repo, conn, run_id)["state"] != "done"


# --- 12, 13, new integration.py:582: workers -----------------------------------------------------

def test_v12_a_merged_held_commit_stays_held_after_the_worker_branch_is_reset(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    d = integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    w1 = wt(repo, run_id, "W-1")
    commit_in(w1, "src/a/x.py", "outside W-1\n")
    bad = git(w1, "rev-parse", "HEAD").strip()
    git(wt(repo, run_id, "T-1"), "merge", "-q", "--no-edit", bad)
    git(w1, "reset", "-q", "--hard", d["worker_base_sha"])            # the evidence leaves the worker branch
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held" and bad in json.dumps(e.value.details)


def test_v13_a_nested_worker_merged_straight_into_the_lead_is_held(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    integration.delegate(repo.root, conn, run_id, delegation("W-2", "W-1", ["src/a/tests/unit/"]))
    commit_in(wt(repo, run_id, "W-2"), "src/a/tests/other.py", "x = 1\n")
    assert integration.worker_check(repo.root, conn, run_id, "W-2")["held"]
    git(wt(repo, run_id, "T-1"), "merge", "-q", "--no-edit", f"maestro/{run_id}/W-2")
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held"


def test_v582_a_superseded_delegation_says_so_and_has_a_way_out(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    commit_in(wt(repo, run_id, "W-1"), "src/a/tests/t.py", "x = 1\n")          # in scope, never checked
    t1 = wt(repo, run_id, "T-1")
    before = git(t1, "rev-parse", "HEAD").strip()
    git(t1, "merge", "-q", "--no-edit", f"maestro/{run_id}/W-1")
    resubmit(repo, run_id)
    reviews.start_task(repo.root, conn, run_id, "T-1")
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_superseded" and e.value.details["commits"]
    git(t1, "reset", "-q", "--hard", before)                                     # the documented way out
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"


# --- new workspace.py:32: casefold never widens a scope ------------------------------------------

def test_vcase_a_case_variant_of_an_owned_file_is_a_violation(tmp_path):
    r, base = plain_repo(tmp_path)
    (r / "src").mkdir()
    (r / "src" / "A.py").write_text("x")
    git(r, "add", "src/A.py")
    git(r, "commit", "-q", "-m", "A")
    check = workspace.scope_check(r, "T-1", base, ["src/a.py"], candidate_ref="HEAD")
    assert [v["path"] for v in check["violations"]] == ["src/A.py"] and check["violations"][0]["case_collision"]
    assert not workspace.in_scope("src/A.py", ["src/a.py"])


# --- 16: fake writes ---------------------------------------------------------------------------

def test_v16_a_hard_link_to_an_outside_file_is_never_written_through(tmp_path):
    work, outside = tmp_path / "wt", tmp_path / "outside.txt"
    work.mkdir()
    outside.write_text("keep")
    os.link(outside, work / "h.txt")
    res = FakeAdapter({"claude_lead": {"write": {"h.txt": "overwritten"}}}).implement(
        work, tmp_path, {"role": "claude_lead"}, prompt="", out_dir=tmp_path / "o", job_id="j")
    assert res.failure == "adapter_error" and outside.read_text() == "keep"


def test_v16_a_directory_swapped_for_a_symlink_after_checking_cannot_escape(tmp_path, monkeypatch):
    from maestro.adapters import fake
    work, outside = tmp_path / "wt", tmp_path / "outside"
    (work / "d").mkdir(parents=True)
    outside.mkdir()
    real = fake._inside

    def inside(worktree, rel):  # the race: d becomes a symlink right after the check
        out = real(worktree, rel)
        (work / "d").rmdir()
        (work / "d").symlink_to(outside)
        return out

    monkeypatch.setattr(fake, "_inside", inside)
    res = FakeAdapter({"claude_lead": {"write": {"d/x.txt": "escaped"}}}).implement(
        work, tmp_path, {"role": "claude_lead"}, prompt="", out_dir=tmp_path / "o", job_id="j")
    assert not (outside / "x.txt").exists() and res.failure == "adapter_error"


# --- 22, new base.py:220: process groups ----------------------------------------------------------

def test_v22_a_failed_group_record_kills_the_cli_and_fails_the_attempt(tmp_path, monkeypatch):
    real_write, real_popen, started = Path.write_text, subprocess.Popen, []

    def write_text(self, *a, **kw):
        if "pgid" in self.name:
            raise OSError("disk full")
        return real_write(self, *a, **kw)

    def popen(*a, **kw):
        started.append(real_popen(*a, **kw))
        return started[-1]

    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(adapter_base.subprocess, "Popen", popen)
    res = new_result("x", {"role": "r"}, "j", "A-1", tmp_path)
    try:
        run_cli(res, sys.executable, ["-c", "import time; time.sleep(30)", "P"], "P", 2, tmp_path, {}, 60,
                tmp_path / "out")
    except OSError:
        pass
    proc = started[0]
    alive = proc.poll() is None
    if alive:
        proc.kill()
        proc.wait()
    assert not alive and res.failure == "launch_failed"


def test_v220_a_stale_group_record_never_kills_an_unrelated_group(tmp_path):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        (tmp_path / "A-old").mkdir()
        (tmp_path / "A-old" / adapter_base.PGID_FILE).write_text(str(other.pid))   # no identity recorded
        adapter_base.kill_attempt_groups(tmp_path)
        time.sleep(0.2)
        assert other.poll() is None and not (tmp_path / "A-old" / adapter_base.PGID_FILE).exists()
    finally:
        other.kill()
        other.wait()


# --- 23: candidate artifacts across plan versions -----------------------------------------------

def test_v23_the_same_integrated_commit_under_a_wider_v2_plan(repo, spawned):
    run_id, conn = c_ready(repo)
    first = reviews.request_review(repo.root, conn, run_id)
    plan = json.loads((run_dir(repo, run_id) / "plan-v1.json").read_text())
    resubmit(repo, run_id, integration={**plan["integration"], "owned_paths": ["tests/integration/"]})
    for t in ("T-1", "T-2"):
        reviews.start_task(repo.root, conn, run_id, t)
        ready(repo, conn, run_id, t)
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing" and out["candidate_sha"] == first["candidate_sha"]


# --- 24: a rewound task rebuilds the integration ---------------------------------------------------

def test_v24_a_task_rewound_to_an_integrated_ancestor_rebuilds_the_integration(repo, spawned, monkeypatch):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}, "codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-1", "T-2")
    t1 = wt(repo, run_id, "T-1")
    c1 = git(t1, "rev-parse", "HEAD").strip()
    commit_in(t1, "src/a/x.py", A2)
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    monkeypatch.setattr(reviews, "_checkout", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        reviews.request_review(repo.root, conn, run_id)
    monkeypatch.undo()
    git(t1, "reset", "-q", "--hard", c1)
    ready(repo, conn, run_id, "T-1")
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing"
    iwt = wt(repo, run_id, "integration")
    assert (iwt / "src" / "a" / "x.py").read_text() == A1


# --- 25, new reviews.py:1146: runtime commits never use the live index ----------------------------

def glue_ready(repo):
    run_id, conn = c_ready(repo, glue=["tests/integration/"])
    reviews.request_review(repo.root, conn, run_id)
    iwt = wt(repo, run_id, "integration")
    (iwt / "tests" / "integration").mkdir(parents=True)
    (iwt / "tests" / "integration" / "test_glue.py").write_text("x = 1\n")
    return run_id, conn, iwt


def changed_in_last_commit(path):
    return set(git(path, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split())


def test_v25_a_path_staged_after_the_index_check_never_enters_the_commit(repo, spawned, monkeypatch):
    run_id, conn, iwt = glue_ready(repo)
    real = reviews._staged_paths

    def staged_paths(w, *a, **kw):
        out = real(w, *a, **kw)
        (iwt / "src" / "b" / "y.py").write_text("sneaked\n")
        git(iwt, "add", "src/b/y.py")
        return out

    monkeypatch.setattr(reviews, "_staged_paths", staged_paths, raising=False)
    try:
        reviews.request_review(repo.root, conn, run_id)
    except MaestroError:
        pass
    assert "src/b/y.py" not in changed_in_last_commit(iwt)
    assert git(iwt, "log", "-1", "--format=%s").strip() == "maestro: integration additions"


def test_v1146_a_rejected_runtime_commit_never_unstages_other_work(repo, spawned, monkeypatch):
    run_id, conn, iwt = glue_ready(repo)
    real, fired = workspace.uncommitted, []

    def uncommitted(w):  # another writer stages its own work right after the pending check
        out = real(w)
        if not fired and Path(w) == iwt:
            fired.append(1)
            (iwt / "src" / "b" / "y.py").write_text("theirs\n")
            git(iwt, "add", "src/b/y.py")
        return out

    monkeypatch.setattr(workspace, "uncommitted", uncommitted)
    try:
        reviews.request_review(repo.root, conn, run_id)
    except MaestroError:
        pass
    assert "src/b/y.py" in git(iwt, "diff", "--cached", "--name-only").split()   # still staged
    assert "src/b/y.py" not in changed_in_last_commit(iwt)


# --- 26: delegation re-checks the plan inside its transaction -------------------------------------

def test_v26_a_delegation_paused_across_a_plan_change_is_refused(repo, spawned, monkeypatch):
    run_id, conn = setup_c(repo, {})
    reviews.start_task(repo.root, conn, run_id, "T-1")
    real, fired = workspace.in_scope, []

    def in_scope(*a, **kw):
        if not fired:
            fired.append(1)
            resubmit(repo, run_id)
        return real(*a, **kw)

    monkeypatch.setattr(workspace, "in_scope", in_scope)
    with pytest.raises(MaestroError) as e:
        integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    assert e.value.code == "version_conflict"
    assert conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0] == 0


# --- 28, new review_routing.py:125, :140: policy parsing -------------------------------------------

@pytest.mark.parametrize("extra", ["1: x\nzzz: y\n", "extra: 2024-13-45\n"])
def test_v28_odd_keys_and_values_are_policy_errors(repo, extra):
    _, out = submit(repo, [INDEP], SEC_POLICY + extra)
    assert out["error"]["code"] == "invalid_review_policy", out


MERGED = """schema_version: 1
default_class: routine
classes:
  routine: &routine
    min_slots: [{mode: independent, phases: [initial]}]
    isolation: materialized_packet
    reveal: after_all_initial
  other:
    <<: *routine
"""


def test_v125_yaml_merge_keys_are_accepted(repo):
    _, out = submit(repo, [INDEP], MERGED)
    assert out["ok"], out


def test_v140_a_huge_slot_minimum_is_a_policy_error_not_a_crash(repo):
    many = "".join("      - {mode: independent, phases: [initial]}\n" for _ in range(505))
    policy = f"""schema_version: 1
default_class: big
classes:
  big:
    min_slots:
{many}    isolation: materialized_packet
    reveal: after_all_initial
"""
    _, out = submit(repo, [INDEP], policy)
    assert out["error"]["code"] == "invalid_review_policy" and "64" in out["error"]["message"]


# --- 30: a queued worker checks the frozen policy --------------------------------------------------

def test_v30_a_queued_worker_checks_the_policy_before_calling_the_reviewer(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    (run_dir(repo, run_id) / "review-policy-v1.json").unlink()
    try:
        reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    except MaestroError:
        pass
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE method='review'").fetchone()[0] == 0
    assert reviews.job(conn, run_id, job_id)["state"] == "failed"


# --- new workspace.py:18: SHA-256 repositories --------------------------------------------------------

def test_vsha256_scope_checks_work_in_a_sha256_repository(tmp_path):
    r = tmp_path / "s"
    r.mkdir()
    git(r, "init", "-q", "--object-format=sha256")
    git(r, "commit", "-q", "--allow-empty", "-m", "base")
    base = git(r, "rev-parse", "HEAD").strip()
    (r / "src").mkdir()
    (r / "src" / "x.py").write_text("x")
    git(r, "add", "src/x.py")
    git(r, "commit", "-q", "-m", "x")
    check = workspace.scope_check(r, "T-1", base, ["src/"], candidate_ref="HEAD")
    assert len(base) == 64 and check["ok"] and [c["path"] for c in check["changes"]] == ["src/x.py"]


# --- new integration.py:215: a missing worktree at completion -------------------------------------

def test_v215_a_removed_task_worktree_sends_the_run_back_for_rework(repo, spawned):
    run_id, conn = c_ready(repo)
    reviews.request_review(repo.root, conn, run_id)
    git(repo.root, "worktree", "remove", "--force", str(wt(repo, run_id, "T-2")))
    drive(repo, run_id)
    assert respond_all(repo, conn, run_id)["state"] == "implementing"
    assert repo.flow("status", run_id)["parallel"]["integration"]["inputs_current"] is False


# --- new reviews.py:381: temporary packets ------------------------------------------------------------

def test_v381_a_packet_dir_is_removed_when_materialization_fails(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    before = tmp_packets()

    def materialize(pk, dest):
        (Path(dest) / "partial").write_text("prior findings")
        raise MaestroError("boom", code="materialize_mismatch")

    monkeypatch.setattr(packets, "materialize", materialize)
    with pytest.raises(MaestroError):
        reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    assert tmp_packets() - before == set()


def test_v381_restart_sweeps_packet_dirs_left_by_a_killed_worker(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    left = Path(tempfile.mkdtemp(prefix=f"maestro-packet-{run_id}-{job_id}-"))
    (left / "prior.json").write_text("findings")
    conn.execute("UPDATE review_jobs SET state='interrupted' WHERE job_id=?", (job_id,))
    reviews.resume(repo.root, conn, run_id, restart=True)
    assert not left.exists()
