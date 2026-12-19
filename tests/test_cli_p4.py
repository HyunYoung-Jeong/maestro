"""P4 CLI contracts (§6): plan, models, context, memory, ready, reviews, decide, status next_command."""

import json

from maestro.artifacts import sha256

from conftest import git
from test_review_loop import FINDING, V1, implement, respond, review, setup_run, wait_done


def test_query_commands_and_context(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    assert repo.flow("status", run_id)["next_command"] == f"./dev/flow context {run_id} --task TASK"
    plan = repo.flow("plan", run_id)
    assert plan["mode"] == "claude_lead" and plan["tasks"][0]["owner"] == "claude" and plan["policy_hash"]
    assert repo.flow("models")["roles"]["codex_reviewer"]["adapter"] == "codex"
    m = repo.flow("models", run_id)
    assert m["adapters_mode"] == "fake" and m["invocations"] == [] and "codex_reviewer" in m["plan_roles"]

    ctx = repo.flow("context", run_id, "--task", "T-1")
    assert ctx["state"] == "implementing" and ctx["level"] == "L2" and ctx["role"] == "claude_lead"
    assert repo.flow("context", run_id, "--task", "T-1")["packet_id"] == ctx["packet_id"]  # same inputs
    assert repo.flow("context", run_id, "--task", "T-9")["error"]["code"] == "unknown_task"

    snap_id = repo.flow("memory", "status", run_id)["snapshot_id"]
    assert snap_id
    req = {"requester_role": "lead", "job_id": "lead-T-1", "purpose": "look up retries", "level": "L1",
           "snapshot_id": snap_id}
    ok = repo.flow("context", "request", run_id, "--task", "T-1", "--file", repo.save("cr.json", req))
    assert ok["status"] == "accepted" and ok["packet"]["status"] == "ready"
    wide = repo.flow("context", "request", run_id, "--task", "T-1",
                     "--file", repo.save("cr.json", {**req, "level": "L3"}))
    assert wide["status"] == "rejected" and wide["code"] == "level_above_plan"

    implement(repo, conn, run_id)
    rd = repo.flow("ready", run_id, "--task", "T-1")
    assert repo.flow("ready", run_id, "--task", "T-1")["candidate_id"] == rd["candidate_id"]
    assert repo.flow("status", run_id)["next_command"] == f"./dev/flow review {run_id}"
    r = review(repo, run_id)
    assert r["candidate_id"] == rd["candidate_id"]
    wait_done(repo, run_id, r["job_id"])
    jobs = repo.flow("reviews", run_id)["jobs"]
    assert len(jobs) == 1 and jobs[0]["state"] == "done" and jobs[0]["invocations"] == 1 and not jobs[0]["stale"]
    assert jobs[0]["cost_usd"]["value"] is None and jobs[0]["cost_usd"]["reported_calls"] == 0  # F-22: as reported
    assert len(repo.flow("models", run_id)["invocations"]) == 2
    st = repo.flow("status", run_id)
    assert st["state"] == "responding" and st["next_command"] == f"./dev/flow respond {run_id} --file FILE"
    respond(repo, run_id, r["jobs"][0], [])
    assert repo.flow("status", run_id)["next_command"] is None


def test_memory_proposals(repo):
    run_id, _ = setup_run(repo, {})
    text = "# Lesson\nCheck the job id first.\n"
    prop = {"source_id": "memory/lessons/x", "revision": 1, "kind": "episodic", "title": "Lesson",
            "locator": "docs/memory/lessons/x.md", "sha256": sha256(text.encode()), "scope": ["project"],
            "allowed_destinations": ["claude"], "source_commit": "HEAD", "reason": "learned"}
    first = repo.flow("memory", "propose", run_id, "--file", repo.save("p.json", prop))
    assert first["state"] == "pending" and first["created"]
    assert repo.flow("memory", "propose", run_id, "--file", repo.save("p.json", prop))["created"] is False
    assert [p["key"] for p in repo.flow("memory", "proposals", run_id)["proposals"]] == [first["key"]]
    assert repo.flow("memory", "status", run_id)["proposals"] == {"pending": 1}


def test_decide_project_scope_commits_decision(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}},
                                    "codex_reviewer": {"findings": [FINDING]}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    respond(repo, run_id, r["jobs"][0], [{"finding_id": "F-01", "status": "needs_user"}])
    assert repo.flow("status", run_id)["state"] == "needs_decision"
    doc = {"decision": "Resume continues the review on the same candidate.", "reason": "user confirmed",
           "evidence": "local terminal answer"}
    assert repo.flow("decide", run_id, "--scope", "project", "--file",
                     repo.save("d.json", doc))["error"]["code"] == "branch_required"
    out = repo.flow("decide", run_id, "--scope", "project", "--branch", "main", "--file", repo.save("d.json", doc))
    assert out["status"] == "committed" and out["state"] == "implementing"
    did = out["decision_id"]
    log = git(repo.root, "log", "--format=%H", "main", "--", f"docs/decisions/{did}.md").split()
    assert log == [out["commit_sha"]]
    assert git(repo.root, "show", "--name-only", "--format=", out["commit_sha"]).split() == [f"docs/decisions/{did}.md"]
    again = repo.flow("decide", run_id, "--scope", "project", "--branch", "main", "--file", repo.save("d.json", doc))
    assert again["decision_id"] == did and again["status"] == "already_committed"
    assert repo.flow("decide", run_id, "--retry-commit")["error"]["code"] == "no_pending_decision"


def test_decide_project_pending_then_retry(repo):
    run_id, _ = setup_run(repo, {})
    repo.write("docs/decisions/wip.md", "uncommitted\n")  # blocks the checked-out branch (§3.1)
    doc = {"decision": "d", "reason": "r", "evidence": "e"}
    out = repo.flow("decide", run_id, "--scope", "project", "--branch", "main", "--file", repo.save("d.json", doc))
    assert out["status"] == "decision_pending" and "--retry-commit" in out["next_command"]
    head = git(repo.root, "rev-parse", "main")
    assert repo.flow("decide", run_id, "--retry-commit")["status"] == "decision_pending"
    assert git(repo.root, "rev-parse", "main") == head
    (repo.root / "docs" / "decisions" / "wip.md").unlink()
    done = repo.flow("decide", run_id, "--retry-commit", "--decision", out["decision_id"])
    assert done["status"] == "committed" and done["decision_id"] == out["decision_id"]


def test_new_takes_memory_snapshot(repo):
    out = repo.flow("new")
    assert out["memory_snapshot"]["status"] == "ready"
    snap = json.loads((repo.root / ".maestro" / "runs" / out["run_id"] / "memory-snapshot-v1.json").read_text())
    assert snap["base_sha"] == out["base_sha"]


def test_context_request_reads_memory_only_when_accepted_and_as_the_concrete_role(repo, monkeypatch):  # F-14
    from maestro import reviews
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    repo.flow("context", run_id, "--task", "T-1")
    snap_id = repo.flow("memory", "status", run_id)["snapshot_id"]
    roles = []
    real = reviews._memory
    monkeypatch.setattr(reviews, "_memory", lambda *a, **kw: roles.append(kw["role"]) or real(*a, **kw))
    req = {"requester_role": "lead", "job_id": "lead-T-1", "purpose": "look up retries", "snapshot_id": snap_id}
    wide = repo.flow("context", "request", run_id, "--task", "T-1", "--file",
                     repo.save("cr.json", {**req, "level": "L3"}))
    assert wide["status"] == "rejected" and roles == []  # no grant for a request that is turned down
    ok = repo.flow("context", "request", run_id, "--task", "T-1", "--file",
                   repo.save("cr.json", {**req, "level": "L2"}))
    assert ok["status"] == "accepted" and roles == ["claude_lead"]  # the role memory-policy scopes are keyed by


def test_context_request_task_must_match_the_task_flag(repo):  # Codex review of F-14
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    repo.flow("context", run_id, "--task", "T-1")
    req = {"requester_role": "lead", "job_id": "lead-T-1", "purpose": "x", "level": "L1", "task_id": "T-2",
           "snapshot_id": repo.flow("memory", "status", run_id)["snapshot_id"]}
    out = repo.flow("context", "request", run_id, "--task", "T-1", "--file", repo.save("cr.json", req))
    assert out["error"]["code"] == "invalid_request"
