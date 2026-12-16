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


def test_real_lead_without_effort_entry_is_refused_before_any_call(repo, monkeypatch):
    run_id, conn = setup_run(repo, {}, mode="codex_lead")            # astra: model_id set, no effort_map
    monkeypatch.setenv("MAESTRO_ADAPTERS", "real")
    with pytest.raises(MaestroError) as e:
        reviews.lead_implement(repo.root, conn, run_id, "T-1")
    assert e.value.code == "role_unconfigured" and "effort_map" in e.value.details["reasons"]["codex_lead"]
    assert conn.execute("SELECT COUNT(*) FROM invocations").fetchone()[0] == 0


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
    assert reviews.real_cap(conn, repo.root, run_id) is None          # fake mode: no real calls at all
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text().replace('mode = "fake"', 'mode = "real"') + "max_real_calls = 2\n")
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
