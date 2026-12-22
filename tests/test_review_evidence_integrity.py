"""ADR-0027 after its code review: what a recovery decision carries, what counts as intact execution evidence,
which candidate a recovery is for, and how it is hashed. Fake adapters only, reviewers run in this process."""

import json
import os
import sqlite3
import subprocess
import sys

import pytest

from maestro import data as data_registry, questions, reviews, store, workspace

from acceptance import PASS, answer, ask, calls, events, final_sha, single, state
from test_p7_parallel import A1, B1, setup_c
from test_review_evidence_roles import (BLIND, BUDGET, INDEP, damaged, edit_results, gap, go, in_process,  # noqa: F401
                                        last_validation, log_of, pick, reviewer)
from test_review_loop import V2

LEAD = {"claude_lead": {"write": {"src/resume.py": V2}}}
FOUR = {"max_review_rounds": 4, "max_review_calls": 8}
OUTPUTS = [sys.executable, "-c", "import json,os,pathlib as p; d=p.Path(os.environ['MAESTRO_OUTPUT_DIR']); "
           "(d/'metrics.json').write_text(json.dumps({'score': 0.5})); (d/'t.csv').write_text('a,b')"]
REPRODUCE = "outputs = true\nreproduce = {runs = 2, tolerance = {score = 0.1}}\n"


def wt(repo, run_id, task="T-1"):
    return repo.root / ".maestro/worktrees" / run_id / task


def commit(tree, rel, text):
    (tree / rel).write_text(text)
    subprocess.run(["git", "-C", str(tree), "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit",
                    "-qam", "someone else's change"], check=True)


def undo(tree):
    subprocess.run(["git", "-C", str(tree), "reset", "-q", "--hard", "HEAD~1"], check=True)


def packets_of(repo, conn, run_id, slot):
    return [json.loads((repo.root / ".maestro/runs" / run_id / "packets" / f"{r[0]}.json").read_text())
            for r in conn.execute("SELECT packet_id FROM review_jobs WHERE run_id=? AND review_slot_id=? ORDER BY round",
                                  (run_id, slot))]


def item(packet, path):
    return next((i["content"] for i in packet["items"] if i["path"] == path), None)


def parked_gap(repo, reviewer, slots=(INDEP,), scenario=LEAD, budget=FOUR, setup=single, **kw):
    """A run parked because an aware reviewer reported missing evidence once."""
    left = [1]

    def once(packet_dir, prompt):
        return [gap()] if (packet_dir / "evidence/checks.json").exists() and left and left.pop() else []
    reviewer(once)
    run_id, conn = setup(repo, scenario, slots=list(slots), budget=budget, **kw)
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out
    return run_id, conn, out


# --- F-01: a recovery decision is the runtime's, not a requirement -------------------------------------

def test_a_retry_answer_never_carries_a_reviewers_finding_to_the_blind_reviewer(repo, reviewer):
    left = [1]

    def once(packet_dir, prompt):
        return [gap()] if (packet_dir / "evidence/checks.json").exists() and left and left.pop() else []
    reviewer(once)
    run_id, conn = single(repo, LEAD, slots=[INDEP, BLIND], budget=FOUR)
    q = ask(repo, conn, run_id, "어느 형식으로 저장할까요?", options=[{"label": "JSON"}, {"label": "CSV"}])
    answer(repo, conn, run_id, q["question_id"], {"choice": "B"})
    out = go(repo, run_id)
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"
    first, second = packets_of(repo, conn, run_id, "R-2")
    assert item(second, "run-decisions.json") == item(first, "run-decisions.json")     # only what the user decided
    [decision] = json.loads(item(second, "run-decisions.json"))
    assert decision["answer"] == "CSV"
    assert "F-02" not in json.dumps(second["items"]) and "근거" not in json.dumps(second["items"], ensure_ascii=False)


def test_free_text_on_a_runtime_checkpoint_is_kept_without_the_runtimes_question(repo, reviewer):
    run_id, conn, out = parked_gap(repo, reviewer, slots=[INDEP, BLIND])
    answer(repo, conn, run_id, out["outcome"]["question_id"], {"answer": "출력은 UTF-8이어야 합니다"})
    assert go(repo, run_id)["state"] == "done"
    [decision] = json.loads(item(packets_of(repo, conn, run_id, "R-2")[1], "run-decisions.json"))
    assert decision["answer"] == "출력은 UTF-8이어야 합니다"
    assert "F-02" not in decision["question"] and "evidence/" not in decision["question"]


# --- F-04: the aware reviewer knows which commit the evidence must be for -------------------------------------

def test_an_aware_reviewer_gets_the_runtimes_candidate_sha(repo, reviewer):
    seen = reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP, BLIND], budget=BUDGET)
    assert go(repo, run_id)["state"] == "done"
    [aware], [blind] = packets_of(repo, conn, run_id, "R-1"), packets_of(repo, conn, run_id, "R-2")
    sha = final_sha(conn, run_id, "T-1")
    assert json.loads(item(aware, "candidate/commit.json"))["candidate_sha"] == sha
    assert item(blind, "candidate/commit.json") is None
    [told] = [p for p in seen if "evidence/checks.json" in p]
    [other] = [p for p in seen if p != told]
    assert "candidate/commit.json" in told and "commit.json" not in other
