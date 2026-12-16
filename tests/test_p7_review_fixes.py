"""Regression tests for the P7 independent review (items 1-32). Each test reproduces the reported
failure and fails without its fix. Fake adapters and in-process workers only (no model calls)."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from maestro import MaestroError, integration, review_routing, reviews, store, workspace
from maestro.adapters import FakeAdapter
from maestro.adapters.base import FINDINGS_SCHEMA, PGID_FILE, check_payload, new_result, run_cli

from conftest import git
from test_p7_parallel import A1, A2, B1, SLOTS, commit_in, conn_of, delegation, drive, implement, ready, \
    respond, setup_c, spawned, state, wt  # noqa: F401  (fixture)
from test_p7_review_routing import BLIND, INDEP, finding, jobs_by, no_advance, submit, verdict
from test_review_loop import FINDING, V1, V2, setup_run

PY_PASS = [sys.executable, "-c", "pass"]


def run_dir(repo, run_id):
    return repo.root / ".maestro" / "runs" / run_id


def resubmit(repo, run_id, **changes):
    """Submit the next plan version (same brief): the run goes back to `specified`."""
    conn = conn_of(repo)
    pv = store.get_run(conn, run_id)["plan_version"]
    plan = json.loads((run_dir(repo, run_id) / f"plan-v{pv}.json").read_text())
    n = pv + 1
    plan.update(plan_version=n, routing_ref=f"routing-v{n}.json", review_policy_ref=f"review-policy-v{n}.json", **changes)
    out = repo.flow("submit", run_id, "--brief", repo.save("b-next.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p-next.json", plan))
    assert out["ok"], out
    return n


def ab_run(repo, steps, slots, writes=(V2, V1), budget=None):
    scenario = {f"claude_lead#{i + 1}": {"write": {"src/resume.py": w}} for i, w in enumerate(writes)}
    scenario |= {f"codex_reviewer#{i + 1}": s for i, s in enumerate(steps)}
    calls = sum(len(s["phases"]) for s in slots)
    return setup_run(repo, scenario, slots=slots, budget=budget or {"max_review_rounds": 2, "max_review_calls": 2 * calls})


def c_ready(repo, **kw):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}},
                                  "codex_lead": {"write": {"src/b/y.py": B1}}, **kw.pop("scenario", {})}, **kw)
    implement(repo, conn, run_id, "T-1", "T-2")
    ready(repo, conn, run_id, "T-1"), ready(repo, conn, run_id, "T-2")
    return run_id, conn


def respond_all(repo, conn, run_id):
    out = None
    for j in reviews.round_jobs(conn, run_id, store.get_run(conn, run_id)["plan_version"]):
        out = respond(repo, conn, run_id, j)
    return out


# --- 1: reviewer isolation ------------------------------------------------------------------------

def test_01_reviewers_run_in_a_packet_dir_outside_the_project(repo, spawned, monkeypatch):
    seen, orig = [], FakeAdapter.review

    def spy(self, packet_dir, schema, role_cfg, budget, *, prompt, **kw):
        files = sorted(p.relative_to(packet_dir).as_posix() for p in Path(packet_dir).rglob("*") if p.is_file())
        seen.append((Path(packet_dir), prompt, files))
        return orig(self, packet_dir, schema, role_cfg, budget, prompt=prompt, **kw)

    monkeypatch.setattr(FakeAdapter, "review", spy)
    run_id, conn = ab_run(repo, [{"findings": [finding("F-01", "CANARY-R1")]}, {}, {"verdicts": [verdict("R-1/initial/F-01")]}],
                          [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    drive(repo, run_id)
    assert len(seen) == 3
    for packet_dir, prompt, files in seen:
        assert not packet_dir.resolve().is_relative_to(repo.root.resolve()) and not packet_dir.exists()
        assert str(repo.root) not in prompt and ".maestro" not in prompt and run_id not in prompt
        assert not any("findings.json" in f or "sqlite" in f for f in files)
    assert not any(f.startswith("prior-reviews/") for f in seen[0][2] + seen[1][2])        # none before reveal
    ev = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE type IN "
                                                 "('validation_passed','review_phase_started')")]
    assert {e["isolation_level"] for e in ev} == {"packet_only (filesystem not OS-isolated)"}
    assert {j["isolation"] for j in repo.flow("reviews", run_id)["jobs"]} == {reviews.ISOLATION_LEVEL}


def test_01_reviewer_cli_env_has_no_runtime_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("PWD", "/secret/project")
    monkeypatch.setenv("MAESTRO_FAKE_SCENARIO", "/secret/scenario.json")
    res = new_result("x", {"role": "r"}, "j", "A-1", tmp_path)
    script = ("import os, sys, pathlib; print(pathlib.Path(sys.argv[1]).read_text() == str(os.getpgid(0)), "
              "'PWD' in os.environ, any(k.startswith('MAESTRO_') for k in os.environ))")
    out = run_cli(res, sys.executable, ["-c", script, str(tmp_path / "out" / "A-1" / PGID_FILE), "PROMPT"], "PROMPT",
                  3, tmp_path, {}, 30, tmp_path / "out")
    assert out.split() == ["True", "False", "False"]                 # 22: the CLI's own group is recorded
    assert not (tmp_path / "out" / "A-1" / PGID_FILE).exists()       # and forgotten once it exited


# --- 2, 3, 4: sealed artifacts --------------------------------------------------------------------

def test_02_reveal_verifies_every_sealed_initial(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [{}, {}], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    no_advance(monkeypatch)
    drive(repo, run_id)
    monkeypatch.undo()
    r3 = run_dir(repo, run_id) / jobs_by(conn, run_id)[("R-3", "initial")]["result_ref"]   # not in R-1's packet
    r3.write_text(r3.read_text().replace('"findings": []', '"findings": [] '))
    with pytest.raises(MaestroError) as e:
        reviews.advance(repo.root, conn, run_id, 1, 1)
    assert e.value.code == "artifact_missing" and ("R-1", "reveal") not in jobs_by(conn, run_id)


def test_03_an_artifact_is_hashed_and_parsed_from_one_read(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    real, reads = Path.read_bytes, []

    def read_bytes(self):
        data = real(self)
        if self.name == "plan-v1.json":
            reads.append(1)
            return data if len(reads) == 1 else b'{"swapped": true}'   # a second read sees other bytes
        return data

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    plan = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))
    assert "swapped" not in plan and reads == [1]


def test_04_verdicts_and_completion_use_the_sealed_records_only(repo, spawned, monkeypatch):
    blocking = finding("F-01", "x")
    run_id, conn = ab_run(repo, [{"findings": [blocking]}, {}], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    no_advance(monkeypatch)
    drive(repo, run_id)
    monkeypatch.undo()
    j = jobs_by(conn, run_id)
    conn.execute("UPDATE review_jobs SET result_ref=? WHERE job_id=?",            # point R-1 at R-3's empty result
                 (j[("R-3", "initial")]["result_ref"], j[("R-1", "initial")]["job_id"]))
    with pytest.raises(MaestroError) as e:
        reviews.advance(repo.root, conn, run_id, 1, 1)
    assert e.value.code == "artifact_mismatch"
    with pytest.raises(MaestroError) as e:                                        # and never as "no findings"
        reviews._findings(conn, repo.root, reviews.job(conn, run_id, j[("R-1", "initial")]["job_id"]))
    assert e.value.code == "artifact_mismatch"
    shown = {"items": [{"path": "prior-reviews/R-1-initial.json", "content": json.dumps(
        {"job_id": "j-1", "result_sha256": "ab", "findings": [{**blocking, "ref": "R-1/initial/F-01"}]})}]}
    problem, hashes = review_routing.check_verdicts(shown, {"findings": [], "verdicts": []})
    assert "R-1/initial/F-01" in problem and hashes == {"j-1": "ab"}             # judged against the packet


# --- 5, 6, 20, 21, 24: plan/candidate races -------------------------------------------------------

def test_05_a_delayed_scheduler_never_crosses_plan_versions(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    no_advance(monkeypatch)
    drive(repo, run_id)                                    # v1 initials done; its reveal scheduler is "paused"
    resubmit(repo, run_id)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    drive(repo, run_id)                                    # v2 initials done
    monkeypatch.undo()
    assert reviews.schedule_phase(repo.root, conn, run_id, 1, 1, "reveal") == []   # the old scheduler resumes
    assert reviews.advance(repo.root, conn, run_id, 1, 1) == []
    assert not [j for j in reviews.round_jobs(conn, run_id, 2, 1) if j["phase"] == "reveal"]
    assert len(reviews.advance(repo.root, conn, run_id, 2, 1)) == 1                # v2's own scheduler


def test_06_a_superseded_candidate_is_never_scheduled(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    lead_wt, real, fired = wt(repo, run_id, "T-1"), reviews._slot_packet, []

    def slot_packet(*a, **kw):  # request A has validated; request B records a newer candidate meanwhile
        if not fired:
            fired.append(1)
            commit_in(lead_wt, "src/resume.py", V1)
            other, run = conn_of(repo), store.get_run(conn, run_id)
            frozen = workspace.freeze_candidate(repo.root, run_dir(repo, run_id), run_id, "T-1", run["base_sha"],
                                                lead_wt, ["src/", "tests/"])
            with store.tx(other):
                reviews.record_candidate(other, run_id, 1, "T-1", run["base_sha"], frozen)
        return real(*a, **kw)

    monkeypatch.setattr(reviews, "_slot_packet", slot_packet)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "version_conflict" and state(conn, run_id) == "validating" and not spawned
    out = reviews.request_review(repo.root, conn, run_id)                         # B goes on
    assert out["state"] == "reviewing" and out["candidate_sha"] == git(lead_wt, "rev-parse", "HEAD").strip()


def test_20_a_dead_worker_of_a_superseded_plan_never_interrupts_the_current_one(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [BLIND, INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)                               # v1 jobs stay queued
    resubmit(repo, run_id)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    reviews.request_review(repo.root, conn, run_id)
    no_advance(monkeypatch)
    for j in reviews.round_jobs(conn, run_id, 2, 1):
        reviews.run_job(repo.root, conn_of(repo), run_id, j["job_id"])
    conn.execute("UPDATE review_jobs SET created_ts=? WHERE plan_version=1", (time.time() - 100,))
    assert len(reviews.reconcile(conn, run_id)) == 2                              # the old ones are history
    assert state(conn, run_id) == "reviewing"


def test_21_a_stale_reconcile_never_interrupts_a_requeued_job(repo, spawned, monkeypatch):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    conn.execute("UPDATE review_jobs SET created_ts=? WHERE job_id=?", (time.time() - 100, job_id))
    real_tx, fired = store.tx, []

    @contextmanager
    def tx(c):
        if not fired and c is conn:  # between reconcile's read and its update, another process requeues it
            fired.append(1)
            other = conn_of(repo)
            with real_tx(other):
                other.execute("UPDATE review_jobs SET created_ts=? WHERE job_id=?", (time.time(), job_id))
        with real_tx(c):
            yield c

    monkeypatch.setattr(store, "tx", tx)
    assert reviews.reconcile(conn, run_id) == []
    assert reviews.job(conn, run_id, job_id)["state"] == "queued"


def test_24_stale_inputs_after_a_crash_in_validating_can_be_refreshed(repo, spawned, monkeypatch):
    run_id, conn = c_ready(repo)
    monkeypatch.setattr(reviews, "_checkout", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        reviews.request_review(repo.root, conn, run_id)
    monkeypatch.undo()
    assert state(conn, run_id) == "validating"
    commit_in(wt(repo, run_id, "T-1"), "src/a/x.py", A2)
    assert ready(repo, conn, run_id, "T-1")["status"] == "ready"
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing"


# --- 7-11, 23, 25: integration ------------------------------------------------------------------

def test_07_the_frozen_integration_is_the_verified_commit(repo, spawned, monkeypatch):
    run_id, conn = c_ready(repo)
    real = integration._verify

    def verify(iwt, *a, **kw):
        out = real(iwt, *a, **kw)
        commit_in(iwt, "src/b/y.py", "hijacked\n")       # after verification, before freezing
        return out

    monkeypatch.setattr(integration, "_verify", verify)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "version_conflict"
    assert reviews.latest_candidate(conn, run_id, 1, "integration") is None and not spawned


@pytest.mark.parametrize("kind", ["exec_bit", "symlink"])
def test_08_a_mode_change_of_another_task_file_is_refused(repo, spawned, kind):
    run_id, conn = c_ready(repo, glue=["tests/integration/"], scenario={"codex_lead": {"write": {"src/b/l": "y.py"}}})
    assert reviews.request_review(repo.root, conn, run_id)["integration_prepared"]
    iwt = wt(repo, run_id, "integration")
    if kind == "exec_bit":
        os.chmod(iwt / "src" / "b" / "l", 0o755)
        git(iwt, "add", "src/b/l")
    else:  # a symlink whose target bytes equal the file's bytes: same object id
        (iwt / "src" / "b" / "l").unlink()
        os.symlink("y.py", iwt / "src" / "b" / "l")
        git(iwt, "add", "src/b/l")
    git(iwt, "commit", "-q", "-m", kind)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "integration_mismatch"
    assert any(p["path"] == "src/b/l" and p.get("task_id") == "T-2" for p in e.value.details["problems"])


@pytest.mark.parametrize("change", ["task_head", "task_dirty", "checks", "integration_head"])
def test_09_10_completion_needs_the_reviewed_integration_and_current_inputs(repo, spawned, change):
    run_id, conn = c_ready(repo)
    assert reviews.request_review(repo.root, conn, run_id)["state"] == "reviewing"
    if change == "task_head":
        commit_in(wt(repo, run_id, "T-1"), "src/a/x.py", A2)
    elif change == "task_dirty":
        (wt(repo, run_id, "T-2") / "src" / "b" / "y.py").write_text("dirty\n")
    elif change == "checks":
        cfg = repo.root / "orchestration" / "config.toml"
        cfg.write_text(cfg.read_text().replace('"pass"]', '"pass", "x"]'))
    else:
        commit_in(wt(repo, run_id, "integration"), "src/a/x.py", A2)
    drive(repo, run_id)
    out = respond_all(repo, conn, run_id)                    # clean reviews, every response in
    assert out["state"] == "implementing" and state(conn, run_id) != "done"
    ev = json.loads(conn.execute("SELECT payload FROM events WHERE type='rework_required'").fetchone()[0])
    assert ev["reason"] == "inputs_changed" and ev["problems"]


def test_11_ready_runs_exactly_the_checks_whose_hash_it_records(repo, spawned, monkeypatch):
    run_id, conn = setup_c(repo, {"codex_lead": {"write": {"src/b/y.py": B1}}})
    implement(repo, conn, run_id, "T-2")
    real_cfg, real_run, inside = reviews.config, reviews._run_checks, []
    swapped = {"checks": {"resume_same_job": {"command": [sys.executable, "-c", "raise SystemExit(3)"]}}}
    monkeypatch.setattr(reviews, "_run_checks", lambda *a, **k: (inside.append(1), real_run(*a, **k))[1])
    monkeypatch.setattr(reviews, "config", lambda root: swapped if inside else real_cfg(root))
    out = ready(repo, conn, run_id, "T-2")                   # config swapped while the checks run
    assert out["status"] == "ready" and out["checks"][0]["command"] == PY_PASS


def test_23_a_new_plan_version_reuses_the_same_integrated_commit(repo, spawned):
    run_id, conn = c_ready(repo)
    first = reviews.request_review(repo.root, conn, run_id)
    resubmit(repo, run_id)
    for t in ("T-1", "T-2"):
        reviews.start_task(repo.root, conn, run_id, t)
        ready(repo, conn, run_id, t)
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing" and out["candidate_id"] == first["candidate_id"]
    assert (run_dir(repo, run_id) / f"integration/v2/{out['candidate_id']}.json").is_file()


def test_25_integrator_commits_hold_only_the_checked_paths(repo, spawned, monkeypatch):
    run_id, conn = c_ready(repo, glue=["tests/integration/"])
    reviews.request_review(repo.root, conn, run_id)
    iwt = wt(repo, run_id, "integration")
    head = git(iwt, "rev-parse", "HEAD").strip()
    (iwt / "tests" / "integration").mkdir(parents=True)
    (iwt / "tests" / "integration" / "test_glue.py").write_text("x = 1\n")
    real = reviews._stage

    def stage(w, paths):  # someone stages another team's file between the check and the commit
        real(w, paths)
        (iwt / "src" / "b" / "y.py").write_text("sneaked\n")
        git(iwt, "add", "src/b/y.py")

    monkeypatch.setattr(reviews, "_stage", stage)
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "scope_violation" and e.value.details["stray"] == ["src/b/y.py"]
    assert git(iwt, "rev-parse", "HEAD").strip() == head


# --- 12, 13, 26: workers ------------------------------------------------------------------------

def test_12_every_worker_commit_is_checked_not_only_the_tip(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    w1 = wt(repo, run_id, "W-1")
    commit_in(w1, "src/a/x.py", "outside W-1\n")             # inside the parent's scope, not the worker's
    bad = git(w1, "rev-parse", "HEAD").strip()
    git(w1, "revert", "--no-edit", "HEAD")
    check = integration.worker_check(repo.root, conn, run_id, "W-1")
    assert check["held"] and check["bad_commits"][0]["commit"] == bad
    git(wt(repo, run_id, "T-1"), "merge", "-q", "--no-edit", bad)
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held" and bad in e.value.details["delegations"][0]["commits"]


def test_13_a_nested_worker_keeps_its_narrower_scope(repo, spawned):
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/x.py": A1}}})
    implement(repo, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    integration.delegate(repo.root, conn, run_id, delegation("W-2", "W-1", ["src/a/tests/unit/"]))
    w1, w2 = wt(repo, run_id, "W-1"), wt(repo, run_id, "W-2")
    commit_in(w2, "src/a/tests/other.py", "x = 1\n")         # inside W-1's scope, outside W-2's
    assert integration.worker_check(repo.root, conn, run_id, "W-2")["held"]
    git(w1, "merge", "-q", "--no-edit", f"maestro/{run_id}/W-2")
    check = integration.worker_check(repo.root, conn, run_id, "W-1")
    assert check["held"] and check["nested_held"][0]["task_id"] == "W-2"
    git(wt(repo, run_id, "T-1"), "merge", "-q", "--no-edit", f"maestro/{run_id}/W-1")
    with pytest.raises(MaestroError) as e:
        ready(repo, conn, run_id, "T-1")
    assert e.value.code == "delegation_held"


def test_26_delegations_of_a_superseded_plan_are_invalid(repo, spawned):
    run_id, conn = setup_c(repo, {})
    reviews.start_task(repo.root, conn, run_id, "T-1")
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", ["src/a/tests/"]))
    plan = json.loads((run_dir(repo, run_id) / "plan-v1.json").read_text())
    plan["tasks"][0]["owned_paths"] = ["src/a/x.py"]                              # v2 takes src/a/tests/ away
    resubmit(repo, run_id, tasks=plan["tasks"])
    with pytest.raises(MaestroError) as e:
        integration.delegate(repo.root, conn, run_id, delegation("W-2", "W-1", ["src/a/tests/unit/"]))
    assert e.value.code == "invalid_delegation" and "under plan v1" in str(e.value)
    with pytest.raises(MaestroError) as e:
        integration.worker_check(repo.root, conn, run_id, "W-1")
    assert e.value.code == "delegation_superseded"


# --- 14, 27, 15, 32, 16: paths, git output, submodules, fake writes ------------------------------

@pytest.mark.parametrize("a, b", [("src/Auth/", "src/auth/"), ("café/", "café/")])
def test_14_case_and_unicode_aliases_overlap(repo, a, b):
    run_id = repo.flow("new", "--topic", "parallel")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    plan = repo.json_file("plan-v3-parallel.json", run_id=run_id)
    plan["tasks"][0]["owned_paths"], plan["tasks"][1]["owned_paths"] = [a], [b]
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p.json", plan))["error"]
    assert out["code"] == "invalid_plan" and "overlap" in out["message"]
    assert workspace.in_scope(b + "x.py", [a])


def test_14_policy_rules_match_case_aliases(repo):
    policy = SEC_POLICY.replace("paths: [src/auth/]", "paths: [SRC/]")
    _, out = submit(repo, [INDEP], policy)                       # the plan owns src/, the rule says SRC/
    assert out["error"]["code"] == "invalid_plan" and out["error"]["risk_class"] == "security"


def plain_repo(tmp_path):
    r = tmp_path / "plain"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "commit", "-q", "--allow-empty", "-m", "base")
    return r, git(r, "rev-parse", "HEAD").strip()


def test_27_a_cr_in_a_filename_is_never_read_as_lf(tmp_path):
    r, base = plain_repo(tmp_path)
    (r / "x\ry").write_text("1")
    subprocess.run(["git", "-C", str(r), "add", "--", "x\ry"], check=True)
    git(r, "commit", "-q", "-m", "cr")
    check = workspace.scope_check(r, "T-1", base, ["x\ny"], candidate_ref="HEAD")
    assert [v["path"] for v in check["violations"]] == ["x\ry"]


def test_15_a_gitlink_change_is_a_violation_whatever_the_config(tmp_path):
    r, base = plain_repo(tmp_path)
    git(r, "update-index", "--add", "--cacheinfo", f"160000,{base},src/sub")
    git(r, "commit", "-q", "-m", "gitlink")
    git(r, "config", "diff.ignoreSubmodules", "all")
    check = workspace.scope_check(r, "T-1", base, ["src/"], candidate_ref="HEAD")
    assert check["violations"] and check["violations"][0]["gitlink"] and not check["ok"]


def test_32_a_base_ref_is_never_parsed_as_an_option(tmp_path):
    r, _ = plain_repo(tmp_path)
    with pytest.raises(MaestroError) as e:
        workspace.scope_check(r, "T-1", "--ignore-all-space", ["src/"], candidate_ref="HEAD")
    assert e.value.code == "git_error"
    with pytest.raises(MaestroError):
        workspace._diff_changes(r, "--ignore-all-space", "HEAD")


@pytest.mark.parametrize("rel", ["../escape.txt", "ABSOLUTE", "link/x.txt"])
def test_16_fake_lead_writes_stay_inside_the_worktree(tmp_path, rel):
    work, outside = tmp_path / "wt", tmp_path / "outside"
    work.mkdir(), outside.mkdir()
    rel = str(outside / "abs.txt") if rel == "ABSOLUTE" else rel
    (work / "link").symlink_to(outside)
    res = FakeAdapter({"claude_lead": {"write": {"ok.txt": "fine", rel: "escaped"}}}).implement(
        work, tmp_path, {"role": "claude_lead"}, prompt="", out_dir=tmp_path / "o", job_id="j")
    assert res.failure == "adapter_error"
    assert not (tmp_path / "escape.txt").exists() and not (outside / "x.txt").exists()
    assert not (outside / "abs.txt").exists()


# --- 17-19, 28-31: policy, schemas --------------------------------------------------------------

SEC_POLICY = """schema_version: 1
default_class: routine
classes:
  routine:
    min_slots: [{mode: independent, phases: [initial]}]
    isolation: materialized_packet
    reveal: after_all_initial
  security:
    min_slots:
      - {mode: independent, phases: [initial]}
      - {mode: adversarial, phases: [initial]}
    isolation: materialized_packet
    reveal: after_all_initial
rules:
  - {paths: [src/auth/], class: security}
"""


def test_17_integrator_owned_paths_are_classified(repo):
    repo.write("orchestration/review-policy.yaml", SEC_POLICY)
    run_id = repo.flow("new", "--topic", "parallel")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    plan = repo.json_file("plan-v3-parallel.json", run_id=run_id, review_slots=SLOTS, contract_refs=[])
    plan["integration"]["owned_paths"] = ["src/auth/"]
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p.json", plan))["error"]
    owner_task = next(t["task_id"] for t in plan["tasks"] if t["owner"] == plan["integration"]["owner"])
    assert out["code"] == "invalid_plan" and out["risk_class"] == "security" and out["task_id"] == owner_task


TWO_INDEPENDENT = """schema_version: 1
default_class: double
classes:
  double:
    min_slots:
      - {mode: independent, phases: [initial]}
      - {mode: independent, phases: [initial]}
    isolation: materialized_packet
    reveal: after_all_initial
"""


def test_18_each_minimum_slot_needs_its_own_plan_slot(repo):
    _, out = submit(repo, [INDEP], TWO_INDEPENDENT)
    assert out["error"]["code"] == "invalid_plan" and out["error"]["risk_class"] == "double"
    _, out = submit(repo, [INDEP, {**INDEP, "slot_id": "R-4"}], TWO_INDEPENDENT)
    assert out["ok"]


def test_19_no_policy_removes_the_independent_floor(repo):
    blind_only = TWO_INDEPENDENT.replace("""      - {mode: independent, phases: [initial]}
      - {mode: independent, phases: [initial]}""", "      - {mode: blind, phases: [initial]}")
    _, out = submit(repo, [{**BLIND, "phases": ["initial"]}], blind_only)
    assert out["error"]["code"] == "invalid_plan" and out["error"]["risk_class"] == "floor"


@pytest.mark.parametrize("policy", [
    SEC_POLICY.replace("{mode: adversarial,", "{mode: [],"),
    SEC_POLICY.replace("default_class: routine", "default_class: []"),
    SEC_POLICY.replace("class: security}", "class: []}"),
    SEC_POLICY.replace("isolation: materialized_packet\n    reveal", "isolation: {a: 1}\n    reveal", 1),
    SEC_POLICY + "rules: []\n",                                            # 29: duplicate key
    SEC_POLICY.replace("  security:\n", "  routine:\n    min_slots: [{mode: blind, phases: [initial]}]\n"
                       "    isolation: materialized_packet\n    reveal: after_all_initial\n  security:\n"),
])
def test_28_29_malformed_or_duplicated_policy_fields_are_refused(repo, policy):
    _, out = submit(repo, [INDEP], policy)
    assert out["error"]["code"] == "invalid_review_policy", out


@pytest.mark.parametrize("damage", ["delete", "modify"])
def test_30_a_damaged_frozen_policy_blocks_review_and_done(repo, spawned, damage):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    frozen = run_dir(repo, run_id) / "review-policy-v1.json"
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    reviews.run_job(repo.root, conn_of(repo), run_id, job_id)
    assert state(conn, run_id) == "responding"
    frozen.unlink() if damage == "delete" else frozen.write_text(frozen.read_text().replace("routine", "relaxed"))
    with pytest.raises(MaestroError) as e:
        respond(repo, conn, run_id, reviews.job(conn, run_id, job_id))
    assert e.value.code == "artifact_missing" and state(conn, run_id) == "responding"


def test_30_a_damaged_frozen_policy_blocks_a_review_request(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    (run_dir(repo, run_id) / "review-policy-v1.json").unlink()
    with pytest.raises(MaestroError) as e:
        reviews.request_review(repo.root, conn, run_id)
    assert e.value.code == "artifact_missing" and not spawned


@pytest.mark.parametrize("fid", ["", "a\nb", " "])
def test_31_a_finding_id_must_be_usable_in_a_verdict_ref(fid, tmp_path):
    res = check_payload(new_result("x", {}, "j", None, tmp_path), {"findings": [{**FINDING, "id": fid}]}, FINDINGS_SCHEMA)
    assert res.failure == "schema_violation"
    ok = check_payload(new_result("x", {}, "j", None, tmp_path), {"findings": [FINDING], "verdicts": [
        {"ref": "R-1/initial/F-01", "verdict": "confirmed", "grounds": "g"}]}, review_routing.VERDICTS_SCHEMA)
    assert ok.ok


# --- 22: reviewer subprocess lifetime -------------------------------------------------------------

def test_22_restart_kills_the_cli_group_a_killed_worker_left(repo, spawned):
    run_id, conn = ab_run(repo, [], [INDEP])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job_id = reviews.request_review(repo.root, conn, run_id)["job_id"]
    orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    attempt = reviews._job_dir(repo.root, reviews.job(conn, run_id, job_id)) / "attempts" / "A-dead"
    attempt.mkdir(parents=True)
    (attempt / PGID_FILE).write_text(str(orphan.pid))
    conn.execute("UPDATE review_jobs SET state='interrupted' WHERE job_id=?", (job_id,))
    out = reviews.resume(repo.root, conn, run_id, restart=True)
    assert out["resumed"] == [job_id]
    assert orphan.wait(timeout=10) == -signal.SIGKILL and not (attempt / PGID_FILE).exists()
