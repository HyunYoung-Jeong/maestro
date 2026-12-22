"""ADR-0027, third code review (F-07 to F-12): a recovery calls no lead, holds every task's commit and survives a
dismissed finding; each review round is judged, continued and reported by the one validation its reviewers got;
damaged evidence is shown to nobody as a result. Fake adapters only, reviewers run in this process."""

import json
import subprocess
import sys

import pytest

from maestro import integration, reviews, store

from acceptance import calls, events, final_sha, single
from test_p7_parallel import A1, B1, setup_c
from test_review_evidence_integrity import (C_SLOTS, FOUR, LEAD, commit, held_then_done, recovering, reviewed, rounds, wt)
from test_review_evidence_roles import (DEFECT, INDEP, gap, go, in_process, pick, reviewer)  # noqa: F401
from test_review_loop import V2

C_CODE = {"T-1": ("src/a/a.py", A1), "T-2": ("src/b/b.py", B1)}


def by_hand(repo, conn, run_id, task, rel, text):
    """The task's candidate, written and committed by a person: no lead call, no lead_committed event."""
    reviews.start_task(repo.root, conn, run_id, task)
    p = wt(repo, run_id, task) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("")
    subprocess.run(["git", "-C", str(wt(repo, run_id, task)), "add", "-A"], check=True)
    commit(wt(repo, run_id, task), rel, text)


def set_check(repo, cmd):
    """Another command for the registered check: other settings, so another validation."""
    p = repo.root / "orchestration/config.toml"
    p.write_text("\n".join(f"command = {json.dumps(cmd)}" if line.startswith("command = ") else line
                           for line in p.read_text().splitlines()) + "\n")


CHECK_B = [sys.executable, "-c", "pass  # B"]


# --- F-07: a recovery makes no lead call ---------------------------------------------------------------

@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("defect_after", [False, True])
def test_a_recovery_of_a_hand_made_candidate_calls_no_lead(repo, reviewer, parallel, defect_after):
    left = [[gap()], [DEFECT] if defect_after else []]

    def review(packet_dir, prompt):
        return left.pop(0) if (packet_dir / "evidence/checks.json").exists() and left else []
    reviewer(review)
    if parallel:
        run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": A1 + "# lead\n"}},
                                      "codex_lead": {"write": {"src/b/b.py": B1 + "# lead\n"}}},
                               slots=C_SLOTS, budget=FOUR)
        for t, (rel, text) in C_CODE.items():
            by_hand(repo, conn, run_id, t, rel, text)
            integration.ready(repo.root, conn, run_id, t)
        left.insert(1, [])                                   # the other task's reviewer, first round
    else:
        run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": V2 + "# lead\n"}}}, slots=[INDEP],
                              budget=FOUR)
        by_hand(repo, conn, run_id, "T-1", "src/resume.py", V2)
    assert reviews.request_review(repo.root, conn, run_id)["round"] == 1
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out
    [park] = events(conn, run_id, "decision_required")
    pick(repo, conn, run_id, out, "retry")
    out = go(repo, run_id)
    assert out["state"] == "done", out
    if not defect_after:
        assert calls(conn, run_id, method="implement") == 0 and rounds(conn, run_id) == 2
        assert reviewed(conn, run_id) == {park["candidate_id"]}
        assert events(conn, run_id, "completion_verified")[0]["candidate_sha"] == park["candidate_sha"]
    else:                                                    # the recovery is over: a defect is the lead's again
        assert calls(conn, run_id, method="implement") >= 1 and rounds(conn, run_id) == 3


# --- F-08: every task, when a ready check is recorded ----------------------------------------------------

@pytest.mark.parametrize("fails", [True, False])
def test_a_commit_of_another_task_during_a_ready_check_ends_no_recovery(repo, reviewer, monkeypatch, fails):
    run_id, conn, park = recovering(repo, reviewer, parallel=True)
    set_check(repo, CHECK_B)                                 # so the ready checks run again
    was = {t: final_sha(conn, run_id, t) for t in C_CODE}
    before = len(events(conn, run_id, "task_ready"))
    real, hit = reviews._run_checks, []

    def slow(*a, **kw):
        checks = real(*a, **kw)
        if not hit:                                          # T-1's
            hit.append(1)
            commit(wt(repo, run_id, "T-2"), "src/b/b.py", "# meanwhile\n")
            if fails:
                checks[0] |= {"status": "failed", "exit_code": 1}
        return checks
    monkeypatch.setattr(reviews, "_run_checks", slow)
    out = go(repo, run_id)
    assert len(events(conn, run_id, "task_ready")) == before
    assert {t: final_sha(conn, run_id, t) for t in C_CODE} == was
    held_then_done(repo, conn, run_id, park, out, wt(repo, run_id, "T-2"))
    assert calls(conn, run_id, method="implement") == 2      # one per task, before the recovery


# --- F-09: a dismissed finding stays dismissed ------------------------------------------------------------

@pytest.mark.parametrize("moves", [False, True])
def test_a_dismissed_finding_does_not_undo_the_recovery(repo, reviewer, moves):
    left = [[DEFECT, gap()]]
    reviewer(lambda packet_dir, prompt: left.pop() if left else [])
    run_id, conn = single(repo, LEAD, slots=[INDEP], budget=FOUR)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    j = reviews.request_review(repo.root, conn, run_id)["jobs"][0]
    reviews.respond(repo.root, conn, run_id, {
        "job_id": j["job_id"], "scope_id": "T-1", "candidate_id": reviewed(conn, run_id).copy().pop(),
        "responses": [{"finding_id": "F-01", "status": "needs_user", "note": "the person decides"}]})
    out = go(repo, run_id)
    assert out["decision_reason"] == "needs_user", out
    pick(repo, conn, run_id, out, "dismiss_findings")
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out
    park = events(conn, run_id, "decision_required")[-1]
    pick(repo, conn, run_id, out, "retry")
    rework = events(conn, run_id, "rework_required")[-1]
    assert rework.get("reason") == "evidence_recovery" and rework["candidate_id"] == park["candidate_id"]
    assert [f["id"] for f in rework["findings"]] == ["F-02"] and "needs_user" not in rework["statuses"]
    if moves:
        commit(wt(repo, run_id), "src/resume.py", V2 + "# other\n")
        held_then_done(repo, conn, run_id, park, go(repo, run_id), wt(repo, run_id))
    else:
        assert go(repo, run_id)["state"] == "done" and rounds(conn, run_id) == 2
    assert calls(conn, run_id, "claude_lead") == 1 and reviewed(conn, run_id) == {park["candidate_id"]}
