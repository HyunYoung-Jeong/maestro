"""P5 build: effort_map validation, real-call readiness, prompts, runtime commit and scope, cap config."""

import pytest
import yaml

from maestro import MaestroError, model_registry as mr, packets, prompts, reviews, store

from conftest import git
from test_review_loop import FINDING, V1, implement, respond, review, setup_run, wait_done


def models(repo, **registry_extra):
    doc = yaml.safe_load((repo.root / "orchestration" / "models.yaml").read_text())
    for key, extra in registry_extra.items():
        doc["registry"][key].update(extra)
    repo.write("orchestration/models.yaml", yaml.safe_dump(doc))
    return doc


@pytest.mark.parametrize("emap", [[], {"turbo": {"flags": []}}, {"high": {"flags": ["--effort"]}},
                                  {"high": {"flags": [1, 2]}}, {"high": {}}, {"high": {"model_id": ""}},
                                  {"high": {"flags": [], "other": 1}}, {"high": "maybe"}])
def test_effort_map_shape_is_validated(repo, emap):
    models(repo, astra={"effort_map": emap})
    with pytest.raises(MaestroError) as e:
        mr.load_models(repo.root)
    assert e.value.code == "invalid_models"


def test_real_status_needs_model_id_and_effort_entry(repo):
    models(repo, astra={"effort_map": {"high": {"flags": ["-c", "model_reasoning_effort=high"]}}},
           opus={"model_id": "opus-x", "effort_map": {"high": "unsupported"}},
           sonnet={"model_id": "sonnet-x", "effort_map": {"low": {"flags": ["--effort", "low"]}}})
    roles = mr.resolve_roles(mr.load_models(repo.root))
    assert roles["codex_lead"]["real_status"] == "configured"
    assert roles["claude_lead"]["real_status"] == "unsupported"
    assert roles["claude_worker"]["real_status"] == "unconfigured: no effort_map entry for effort 'medium'"
    assert roles["chief_orchestrator"]["real_status"] == "unconfigured: model_id is null"
    assert roles["codex_lead"]["status"] == "configured"            # P2 field unchanged


def test_real_lead_without_effort_entry_is_refused_before_any_call(repo):
    run_id, conn = setup_run(repo, {}, mode="codex_lead", adapters="real")  # astra: model_id, no effort_map
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(repo.root, conn, run_id, "T-1")
    assert e.value.code == "role_unconfigured" and "effort_map" in e.value.details["reasons"]["codex_lead"]
    assert conn.execute("SELECT COUNT(*) FROM invocations").fetchone()[0] == 0
    # refused before the worktree, the packet or any transition
    assert store.get_run(conn, run_id)["state"] == "specified"
    assert not (repo.root / ".maestro" / "worktrees" / run_id).exists()


def test_lead_out_of_scope_change_blocks_and_is_not_committed(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1, "docs/notes.md": "x\n"}}})
    with pytest.raises(MaestroError) as e:
        implement(repo, conn, run_id)
    assert e.value.code == "scope_violation"
    assert {v["path"] for v in e.value.details["violations"]} == {"docs/notes.md"}
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    assert git(wt, "rev-list", "--count", "main..HEAD").strip() == "0"


def test_runtime_commits_with_its_own_identity(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    out = implement(repo, conn, run_id)
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    assert git(wt, "log", "-1", "--format=%an <%ae>|%cn|%s").strip() == \
        "maestro-runtime <maestro@localhost.invalid>|maestro-runtime|maestro: T-1 lead changes"
    assert out["commit"] == git(wt, "rev-parse", "HEAD").strip()


def test_prompts_carry_task_request_criteria_and_previous_findings(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer#1": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "fixed"}])
    run = store.get_run(conn, run_id)
    st = reviews.start_task(repo.root, conn, run_id, "T-1")
    plan = reviews.plan_of(conn, repo.root, run)
    text = prompts.lead(packets.load_packet(conn, repo.root, run_id, st["packet_id"]), plan["tasks"][0],
                        reviews._previous_findings(conn, repo.root, run, "T-1"))
    for needle in ("Resume the run after a crash.", "AC-1", "src/, tests/", "F-01 [blocking]", "Do not commit"):
        assert needle in text
    rp = prompts.reviewer(packets.load_packet(conn, repo.root, run_id, r["jobs"][0]["packet_id"]))
    assert packets.INSTRUCTIONS in rp and "- requirements.json (frozen_spec)" in rp and '{"findings": []}' in rp


def test_real_cap_from_config_and_decisions(repo):
    run_id, conn = setup_run(repo, {})
    assert reviews.real_cap(conn, repo.root, run_id) is None          # fake run: no real calls at all
    run_id, conn = setup_run(repo, {}, adapters="real")
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + "max_real_calls = 2\n")
    assert reviews.real_cap(conn, repo.root, run_id) == 2
    repo.flow("decide", run_id, "--file", repo.save("d.json", {"decision": "two more", "extra_real_calls": 2}))
    assert reviews.real_cap(conn, repo.root, run_id) == 4
    with pytest.raises(MaestroError):
        reviews._start_invocation(conn, run_id, "j", "review", "codex_reviewer", "codex", cap=0)


def test_lead_that_changes_nothing_stops_before_review(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {}})  # the lead call writes no files
    with pytest.raises(MaestroError) as e:
        implement(repo, conn, run_id)
    assert e.value.code == "lead_no_changes"
    assert store.get_run(conn, run_id)["state"] == "needs_decision"
    reviewer_calls = conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND method='review'",
                                  (run_id,)).fetchone()[0]
    assert reviewer_calls == 0


# --- Codex review of P5 (11 items): regression tests ---------------------------------------------

def _inv(conn, run_id):
    return [dict(r) for r in conn.execute("SELECT adapter, method, ok, result FROM invocations WHERE run_id=?"
                                          " ORDER BY id", (run_id,))]


def test_adapter_mode_is_pinned_at_submit(repo, monkeypatch):
    """Item 1: switching config/env to real mid-run never runs a real CLI under a fake row."""
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}, "codex_reviewer": {"findings": []}})
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('mode = "fake"', 'mode = "real"'))
    monkeypatch.setenv("MAESTRO_ADAPTERS", "real")                  # inherited by the detached worker too
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    assert [(i["adapter"], i["method"], i["ok"]) for i in _inv(conn, run_id)] == \
        [("fake", "implement", 1), ("fake", "review", 1)]
    assert repo.flow("models", run_id)["adapters_mode"] == "fake"
    # and the other way round: a real run stays real when the env says fake
    run2, conn2 = setup_run(repo, {}, mode="codex_lead", adapters="real")
    monkeypatch.setenv("MAESTRO_ADAPTERS", "fake")
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(repo.root, conn2, run2, "T-1")
    assert e.value.code == "role_unconfigured" and _inv(conn2, run2) == []


def test_resume_restart_checks_roles_under_the_pinned_mode(repo, monkeypatch):
    """Item 3: --restart never requeues/spawns a job whose role cannot make a real call."""
    run_id, conn = setup_run(repo, {}, mode="codex_lead", adapters="real")   # claude_reviewer unconfigured
    run = store.get_run(conn, run_id)
    with store.tx(conn):
        conn.execute("INSERT INTO review_jobs (job_id, run_id, brief_version, plan_version, candidate_id, round,"
                     " scope_id, reviewer, review_slot_id, phase, role, level, packet_id, state, created_ts,"
                     " created_at, updated_at) VALUES ('j-x',?,?,?,'c',1,'T-1','claude','S-1','initial',"
                     " 'claude_reviewer','L1','p','interrupted',0,'t','t')",
                     (run_id, run["brief_version"], run["plan_version"]))
        conn.execute("UPDATE runs SET state='interrupted', resume_state='reviewing' WHERE run_id=?", (run_id,))
    spawned = []
    monkeypatch.setattr(reviews, "spawn", lambda *a: spawned.append(a))
    with pytest.raises(MaestroError) as e:
        reviews.resume(repo.root, conn, run_id, restart=True)
    assert e.value.code == "role_unconfigured" and spawned == []
    assert conn.execute("SELECT state FROM review_jobs WHERE job_id='j-x'").fetchone()[0] == "interrupted"


def test_effort_entry_needs_flags_or_model_id_from_the_adapter_allowlist(repo):
    """Item 4: empty flags, or flags the adapter does not accept, are `unconfigured` before any call."""
    models(repo, astra={"effort_map": {"high": {"flags": ["--effort", "high"]}}},     # a claude flag on codex
           opus={"model_id": "opus-x", "effort_map": {"high": {"flags": []}}},
           sonnet={"model_id": "sonnet-x", "effort_map": {"medium": {"flags": ["--effort", "medium"]}}})
    roles = mr.resolve_roles(mr.load_models(repo.root))
    assert roles["claude_lead"]["real_status"] == "unconfigured: effort_map['high'] needs non-empty flags or a model_id"
    assert roles["codex_lead"]["real_status"].startswith("unconfigured: effort_map['high'].flags")
    assert roles["claude_worker"]["real_status"] == "configured"
    repo.commit("orchestration/models.yaml", msg="models")
    run_id, conn = setup_run(repo, {}, mode="codex_lead", adapters="real")
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(repo.root, conn, run_id, "T-1")
    assert e.value.code == "role_unconfigured" and store.get_run(conn, run_id)["state"] == "specified"


def _committed_files(wt):
    return set(git(wt, "diff", "--name-only", "main..HEAD").split())


def test_runtime_commits_only_the_scope_checked_paths(repo, monkeypatch):
    """Item 5: a file that appears after the scope check is never swept into the runtime commit."""
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    real_check, seen = reviews.workspace.scope_check, []

    def late_write(*a, **kw):
        out = real_check(*a, **kw)
        if not seen:
            seen.append(1)
            (kw["worktree"] / "docs").mkdir(exist_ok=True)
            (kw["worktree"] / "docs" / "late.md").write_text("late\n")   # out of scope, after the check
        return out
    monkeypatch.setattr(reviews.workspace, "scope_check", late_write)
    with pytest.raises(MaestroError) as e:
        implement(repo, conn, run_id)
    assert e.value.code == "scope_violation"                             # reported, never committed
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    assert _committed_files(wt) == {"src/resume.py"}


def test_runtime_aborts_when_the_index_differs(repo, monkeypatch):
    """Item 5: the commit's index is verified against the approved paths before committing. The
    commit is built in a temporary index (P7 verify, item 25), so the shared index is never reset."""
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    wt = repo.root / ".maestro" / "worktrees" / run_id / "T-1"
    real_staged = reviews._staged_paths

    def staged_extra(w, *a, **kw):
        return real_staged(w, *a, **kw) | {"docs/x.md"}
    monkeypatch.setattr(reviews, "_staged_paths", staged_extra)
    with pytest.raises(MaestroError) as e:
        implement(repo, conn, run_id)
    assert e.value.code == "scope_violation" and e.value.details["stray"] == ["docs/x.md"]
    assert git(wt, "rev-list", "--count", "main..HEAD").strip() == "0"
    assert git(wt, "diff", "--cached", "--name-only").strip() == ""      # the shared index was never used


def test_adapter_exception_still_finishes_the_invocation_row(repo, monkeypatch):
    """Item 9: any adapter exception ends as a failed invocation row (lead and review worker)."""
    from maestro.adapters import FakeAdapter
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})

    def boom(*a, **kw):
        raise RuntimeError("adapter bug")
    real_implement = FakeAdapter.implement
    monkeypatch.setattr(FakeAdapter, "implement", boom)
    with pytest.raises(MaestroError) as e:
        implement(repo, conn, run_id)
    assert e.value.code == "implement_failed" and e.value.details["failure"] == "adapter_error"
    monkeypatch.setattr(FakeAdapter, "implement", real_implement)
    reviews.lead_implement(repo.root, conn, run_id, "T-1", retry=True)  # a failed slot: only an explicit retry
    monkeypatch.setattr(reviews, "spawn", lambda *a: 0)               # run the worker in-process below
    monkeypatch.setattr(FakeAdapter, "review", boom)
    job_id = review(repo, run_id)["job_id"]
    assert reviews.run_job(repo.root, conn, run_id, job_id)["failure"] == "adapter_error"
    rows = _inv(conn, run_id)
    assert [(r["method"], r["ok"]) for r in rows] == [("implement", 0), ("implement", 1), ("review", 0)]
    assert all(r["result"] for r in rows)
