import json
import subprocess

import pytest

from maestro.artifacts import sha256

from conftest import git

DEC_A = "D-20261206-8b4c0ac88ef64be895e098d6f5adc20e"
DEC_B = "D-20261207-0123456789abcdef0123456789abcdef"
ANSWER = "If the code is unchanged, just continue the review.\n"


def start(repo, request=b"Resume the run after a crash.\n"):
    run_id = repo.flow("new", "--topic", "resume")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=request)
    return run_id


def docs(repo, run_id, plan="plan-v3-parallel.json"):
    return (repo.json_file("brief-v2.json", run_id=run_id),
            repo.json_file(plan, run_id=run_id))


def submit(repo, run_id, brief, plan):
    return repo.flow("submit", run_id, "--brief", repo.save("brief.json", brief),
                     "--plan", repo.save("plan.json", plan))


def run_dir(repo, run_id):
    return repo.root / ".maestro" / "runs" / run_id


def test_new_creates_draft(repo):
    out = repo.flow("new")
    rid = out["run_id"]
    assert out["state"] == "draft" and out["base_sha"] == git(repo.root, "rev-parse", "HEAD").strip()
    project = json.loads((repo.root / ".maestro" / "project.json").read_text())
    assert project["project_id"] == out["project_id"]
    assert repo.flow("new")["project_id"] == out["project_id"]  # created once per clone
    st = repo.flow("status", rid)
    assert st["state"] == "draft" and st["next_command"].startswith("./dev/flow attach-request")
    ctx = json.loads((run_dir(repo, rid) / "context-v1.json").read_text())
    assert ctx["decisions"] == [] and ctx["handoffs"] == []  # new project: empty bundle
    assert (run_dir(repo, rid) / "routing-draft.json").is_file()


def test_new_with_request_file(repo, tmp_path):
    req = tmp_path / "task.md"
    req.write_bytes(b"do it\n")
    out = repo.flow("new", "--request", req)
    assert out["request"]["sha256"] == sha256(b"do it\n")
    assert repo.flow("status", out["run_id"])["next_command"].startswith("./dev/flow submit")


def test_new_requires_a_commit(tmp_path, monkeypatch, capsys):
    from maestro.cli import main
    root = tmp_path / "empty"
    root.mkdir()
    git(root, "init", "-q")
    monkeypatch.chdir(root)
    assert main(["new"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "no_base_commit"


def test_attach_request_idempotent_and_no_overwrite(repo):
    rid = repo.flow("new")["run_id"]
    first = repo.flow("attach-request", rid, "--file", "-", stdin=b"hello\n")
    again = repo.flow("attach-request", rid, "--file", "-", stdin=b"hello\n")
    assert first["created"] and not again["created"] and first["sha256"] == again["sha256"]
    seq = repo.flow("status", rid)["last_event_seq"]
    bad = repo.flow("attach-request", rid, "--file", "-", stdin=b"other\n")
    assert bad["error"]["code"] == "artifact_conflict"
    assert (run_dir(repo, rid) / "request.md").read_bytes() == b"hello\n"
    assert repo.flow("status", rid)["last_event_seq"] == seq


def test_attach_answer_idempotent_and_no_overwrite(repo):
    rid = start(repo)
    assert repo.flow("attach-answer", rid, "--question", "Q-1", "--file", "-", stdin=b"a")["created"]
    assert not repo.flow("attach-answer", rid, "--question", "Q-1", "--file", "-", stdin=b"a")["created"]
    bad = repo.flow("attach-answer", rid, "--question", "Q-1", "--file", "-", stdin=b"b")
    assert bad["error"]["code"] == "artifact_conflict"
    bad = repo.flow("attach-answer", rid, "--question", "../x", "--file", "-", stdin=b"b")
    assert bad["error"]["code"] == "invalid_question"


def test_submit_without_request_stays_draft(repo):
    rid = repo.flow("new")["run_id"]
    out = submit(repo, rid, *docs(repo, rid))
    assert out["error"]["code"] == "request_missing"
    assert repo.flow("status", rid)["state"] == "draft"


def test_submit_without_plan(repo):
    rid = start(repo)
    brief, _ = docs(repo, rid)
    out = repo.flow("submit", rid, "--brief", repo.save("brief.json", brief))
    assert out["error"]["code"] == "plan_required"


@pytest.mark.parametrize("plan", ["plan-v3-parallel.json", "plan-v3-claude-lead.json"])
def test_submit_happy_path_and_idempotent(repo, plan):
    rid = start(repo)
    brief, p = docs(repo, rid, plan)
    out = submit(repo, rid, brief, p)
    assert out["state"] == "specified" and not out["idempotent"]
    d = run_dir(repo, rid)
    assert json.loads((d / "brief-v1.json").read_text()) == brief
    assert json.loads((d / "plan-v1.json").read_text()) == p
    routing = json.loads((d / "routing-v1.json").read_text())
    assert routing["policy_hash"] == out["policy_hash"]
    assert routing["roles"]["codex_lead"]["status"] == "configured"
    assert routing["roles"]["claude_lead"]["status"] == "unconfigured"
    st = repo.flow("status", rid)
    assert (st["state"], st["brief_version"], st["plan_version"]) == ("specified", 1, 1)
    assert st["artifacts"]["plan-v1.json"] == sha256((d / "plan-v1.json").read_bytes())

    again = submit(repo, rid, brief, p)
    assert again["idempotent"] and again["state"] == "specified"
    assert repo.flow("status", rid)["last_event_seq"] == st["last_event_seq"]


def test_new_plan_version_for_same_brief(repo):
    rid = start(repo)
    brief, p = docs(repo, rid)
    submit(repo, rid, brief, p)
    changed = {**p, "budget": {"max_review_rounds": 1, "max_review_calls": 2}}
    assert submit(repo, rid, brief, changed)["error"]["code"] == "version_conflict"
    changed.update(plan_version=2, routing_ref="routing-v2.json", review_policy_ref="review-policy-v2.json")
    out = submit(repo, rid, brief, changed)
    assert (out["state"], out["plan_version"]) == ("specified", 2)
    assert (run_dir(repo, rid) / "routing-v2.json").is_file()
    # A different brief under an already frozen brief_version is rejected.
    other = {**brief, "goal": "something else"}
    p3 = {**changed, "plan_version": 3, "routing_ref": "routing-v3.json", "review_policy_ref": "review-policy-v3.json"}
    assert submit(repo, rid, other, p3)["error"]["code"] == "artifact_conflict"


def _verbatim(brief, **ref):
    brief["clarifications"][0].update(source="user_verbatim", answer=ANSWER)
    if ref:
        brief["clarifications"][0]["answer_ref"] = ref


def test_user_verbatim_answer_ok(repo):
    rid = start(repo)
    repo.flow("attach-answer", rid, "--question", "Q-1", "--file", "-", stdin=ANSWER.encode())
    brief, p = docs(repo, rid)
    _verbatim(brief, path="answers/Q-1.md", sha256=sha256(ANSWER.encode()))
    assert submit(repo, rid, brief, p)["state"] == "specified"


def mutate_brief(fn):
    return ("brief", fn)


def mutate_plan(fn):
    return ("plan", fn)


def _set(path, value):
    def fn(doc):
        obj = doc
        for k in path[:-1]:
            obj = obj[k]
        obj[path[-1]] = value
    return fn


REJECTIONS = {
    "unknown_q_in_basis": (mutate_brief(_set(["acceptance", 0, "basis"], ["Q-9"])), "invalid_brief"),
    "verbatim_without_ref": (mutate_brief(lambda b: _verbatim(b)), "invalid_brief"),
    "verbatim_sha_mismatch": (mutate_brief(lambda b: _verbatim(b, path="answers/Q-1.md", sha256="0" * 64)),
                              "invalid_brief"),
    "verbatim_text_mismatch": (mutate_brief(lambda b: (_verbatim(b, path="answers/Q-1.md", sha256=sha256(ANSWER.encode())),
                                                       b["clarifications"][0].update(answer=ANSWER.strip()))),
                               "invalid_brief"),
    "unknown_decision_ref": (mutate_brief(_set(["decision_refs"], [DEC_B])), "invalid_brief"),
    "brief_schema_version": (mutate_brief(_set(["schema_version"], 1)), "unsupported_schema_version"),
    "plan_schema_version": (mutate_plan(_set(["schema_version"], 2)), "unsupported_schema_version"),
    "overlap_dir_prefix": (mutate_plan(_set(["integration", "owned_paths"], ["tests/session/test_x.py"])),
                           "invalid_plan"),
    "overlap_same_dir": (mutate_plan(_set(["tasks", 1, "owned_paths"], ["src/session/"])), "invalid_plan"),
    "path_escape": (mutate_plan(_set(["integration", "owned_paths"], ["../x"])), "invalid_plan"),
    "self_review_task": (mutate_plan(_set(["tasks", 0, "reviewer"], "claude")), "invalid_plan"),
    "self_review_slot": (mutate_plan(_set(["review_slots", 0, "reviewer"], "claude")), "invalid_plan"),
    "missing_ac_coverage": (mutate_brief(lambda b: b["acceptance"].append(
        {"id": "AC-2", "given": "g", "when": "w", "then": "t"})), "invalid_plan"),
    "unknown_criterion": (mutate_plan(_set(["tasks", 0, "criteria"], ["AC-1", "AC-7"])), "invalid_plan"),
    "two_integration_owners": (mutate_plan(_set(["integration", "owner"], ["claude", "codex"])), "invalid_plan"),
    "duplicate_task_id": (mutate_plan(_set(["tasks", 1, "task_id"], "T-1")), "invalid_plan"),
    "unregistered_check": (mutate_plan(_set(["integration", "checks"], ["rm_rf"])), "invalid_plan"),
    "unsupported_mode": (mutate_plan(_set(["mode"], "independent")), "invalid_plan"),
    "budget_too_small": (mutate_plan(_set(["budget"], {"max_review_rounds": 2, "max_review_calls": 3})),
                         "invalid_plan"),
    "routing_ref_mismatch": (mutate_plan(_set(["routing_ref"], "routing-v9.json")), "invalid_plan"),
}


@pytest.mark.parametrize("name", sorted(REJECTIONS))
def test_submit_rejections(repo, name):
    (target, fn), code = REJECTIONS[name]
    rid = start(repo)
    repo.flow("attach-answer", rid, "--question", "Q-1", "--file", "-", stdin=ANSWER.encode())
    brief, plan = docs(repo, rid)
    fn(brief if target == "brief" else plan)
    out = submit(repo, rid, brief, plan)
    assert out["error"]["code"] == code, out
    st = repo.flow("status", rid)
    assert st["state"] == "draft" and st["plan_version"] is None
    assert not (run_dir(repo, rid) / "plan-v1.json").exists()


def test_single_lead_mode_integration_owner(repo):
    rid = start(repo)
    brief, plan = docs(repo, rid, "plan-v3-claude-lead.json")
    plan["integration"]["owner"] = "codex"
    assert submit(repo, rid, brief, plan)["error"]["code"] == "invalid_plan"


def test_tests_dir_does_not_overlap_tests_old(repo):
    rid = start(repo)
    brief, plan = docs(repo, rid, "plan-v3-claude-lead.json")
    plan["integration"]["owned_paths"] = ["tests_old/"]
    assert submit(repo, rid, brief, plan)["state"] == "specified"


def test_context_is_read_from_base_sha(repo):
    repo.write(f"docs/decisions/{DEC_A}.md", "# A\noriginal\n")
    repo.write("docs/handoffs/resume.md", "next: one action\n")
    repo.commit("docs")
    rid = start(repo)
    # After the run starts: commit decision B and edit A in the working tree.
    repo.write(f"docs/decisions/{DEC_B}.md", "# B\n")
    repo.commit("docs")
    repo.write(f"docs/decisions/{DEC_A}.md", "# A\nedited in working tree\n")
    repo.write("docs/decisions/D-20261208-ffffffffffffffffffffffffffffffff.md", "untracked\n")

    ctx = json.loads((run_dir(repo, rid) / "context-v1.json").read_text())
    assert [d["id"] for d in ctx["decisions"]] == [DEC_A]
    assert ctx["decisions"][0]["content"] == "# A\noriginal\n"
    assert [h["path"] for h in ctx["handoffs"]] == ["docs/handoffs/resume.md"]

    brief, plan = docs(repo, rid)
    brief["decision_refs"] = [DEC_B]
    assert submit(repo, rid, brief, plan)["error"]["code"] == "invalid_brief"
    brief["decision_refs"] = [DEC_A]
    assert submit(repo, rid, brief, plan)["state"] == "specified"


def test_models_change_after_submit_keeps_frozen_routing(repo):
    rid = start(repo)
    brief, plan = docs(repo, rid)
    out = submit(repo, rid, brief, plan)
    routing = run_dir(repo, rid) / "routing-v1.json"
    before = routing.read_bytes()
    models = repo.root / "orchestration" / "models.yaml"
    models.write_text(models.read_text().replace("opus: {adapter: claude, model_id: null}",
                                                 "opus: {adapter: claude, model_id: opus-x}"))
    again = submit(repo, rid, brief, plan)
    assert again["idempotent"] and again["policy_hash"] == out["policy_hash"]
    assert routing.read_bytes() == before
    assert json.loads(before)["roles"]["claude_lead"]["status"] == "unconfigured"


def test_models_yaml_validation(repo):
    models = repo.root / "orchestration" / "models.yaml"
    models.write_text(models.read_text().replace("model_ref: opus, effort: high", "model_ref: nope, effort: high", 1))
    # The draft-time snapshot already validates models.yaml.
    assert repo.flow("new")["error"]["code"] == "invalid_models"


def test_unknown_run(repo):
    assert repo.flow("status", "r-0123456789ab")["error"]["code"] == "unknown_run"
    assert repo.flow("status", "../etc")["error"]["code"] == "unknown_run"


def test_submit_rejects_modified_request(repo):
    rid = start(repo)
    path = run_dir(repo, rid) / "request.md"
    path.chmod(0o644)
    path.write_bytes(b"changed\n")
    assert submit(repo, rid, *docs(repo, rid))["error"]["code"] == "request_tampered"
