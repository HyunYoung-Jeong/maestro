"""v0.4.5 review acceptance R02, R07, R09, R10, R14 (P0-3, P1-1): failed checks are fixed by the lead
that owns them, passing work is reused, a merged-candidate failure asks who fixes it, and mode C lead
calls really run at the same time. Fake adapters at the model boundary; real drive, checks and Git."""

import json
import sys

import pytest

from maestro import drive as drive_mod, questions, store

from acceptance import calls, events, prompts, single, state
from test_p7_parallel import A1, A2, B1, setup_c
from test_review_loop import V1, V2

BUGGY = "def a():\n    return 'BUG'\n"
# fails when any tracked .py file under src/ says BUG (task level)
NO_BUG = [sys.executable, "-c", "import pathlib,sys; sys.exit(any('BUG' in p.read_text() for p in "
                                 "pathlib.Path('src').rglob('*.py')))"]
# fails only on the merged tree: a() and b() must not both return 1 (integration level)
NOT_BOTH_ONE = [sys.executable, "-c", "import pathlib as p,sys; a=p.Path('src/a/a.py'); b=p.Path('src/b/b.py'); "
                                      "sys.exit(a.exists() and b.exists() and 'return 1' in a.read_text() "
                                      "and 'return 1' in b.read_text())"]
CHECK_V2 = [sys.executable, "-c", "import pathlib,sys; sys.exit('continue' not in pathlib.Path('src/resume.py').read_text())"]


def go(repo, run_id, **kw):
    return drive_mod.drive(repo.root, store.connect(repo.root / ".maestro"), run_id, **kw)


def per_role(conn, run_id):
    return dict(conn.execute("SELECT role || '.' || method, COUNT(*) FROM invocations WHERE run_id=? GROUP BY 1",
                             (run_id,)).fetchall())


@pytest.mark.parametrize("mode", ["claude_lead", "codex_lead"])  # R02 (Claude lead), R07 (Codex lead, Claude reviewer)
def test_r02_r07_single_lead_fixes_its_failed_checks_and_the_fix_is_reviewed(repo, mode):
    lead, rev = mode.split("_")[0], ("codex" if mode == "claude_lead" else "claude")
    run_id, conn = single(repo, {f"{mode}#1": {"write": {"src/resume.py": V1}},
                                 f"{mode}#2": {"write": {"src/resume.py": V2}}}, check=CHECK_V2, mode=mode)
    out = go(repo, run_id)
    assert out["state"] == "done", out
    assert calls(conn, run_id, mode) == 2 and calls(conn, run_id, f"{rev}_reviewer") == 1
    first, fix = prompts(repo, run_id)
    assert "- CHECKS [blocking]" not in first and "- CHECKS [blocking]" in fix   # the failed check's own finding
    vals = conn.execute("SELECT v.passed, c.candidate_sha FROM validations v JOIN candidates c ON c.run_id=v.run_id AND "
                        "c.candidate_id=v.candidate_id WHERE v.run_id=? ORDER BY v.id", (run_id,)).fetchall()
    assert [v[0] for v in vals] == [0, 1] and vals[0][1] != vals[1][1]   # fail then pass, on two candidates
    reviewed = [r[0] for r in conn.execute("SELECT c.candidate_sha FROM review_jobs j JOIN candidates c ON c.run_id="
                                           "j.run_id AND c.candidate_id=j.candidate_id WHERE j.run_id=?", (run_id,))]
    assert reviewed == [vals[1][1]]                                     # the failed candidate was never reviewed
    n = calls(conn, run_id)
    assert go(repo, run_id)["state"] == "done" and calls(conn, run_id) == n   # a restart adds no call


def test_r09_mode_c_task_check_failure_recalls_only_that_lead_and_reuses_the_other(repo):
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": BUGGY}},
                                  "claude_lead#2": {"write": {"src/a/a.py": A2}},
                                  "codex_lead#1": {"write": {"src/b/b.py": B1}}}, check=NO_BUG)
    out = go(repo, run_id)
    assert out["state"] == "done", out
    roles = per_role(conn, run_id)
    assert roles["claude_lead.implement"] == 2 and roles["codex_lead.implement"] == 1   # T-2 never re-called
    rr = conn.execute("SELECT task_id, status FROM ready_records WHERE run_id=? ORDER BY created_at, task_id",
                      (run_id,)).fetchall()
    assert sorted(map(tuple, rr)) == sorted([("T-1", "not_ready"), ("T-1", "ready"), ("T-2", "ready")])
    first, fix = prompts(repo, run_id, "T-1")
    assert "- CHECKS [blocking]" in fix and "- CHECKS [blocking]" not in first   # T-1's own failed-check evidence
    assert all("- CHECKS [" not in p for p in prompts(repo, run_id, "T-2"))      # never sent to the other lead
    merged = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND task_id='integration' "
                          "ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()[0]
    reviewed = {r[0] for r in conn.execute("SELECT c.candidate_sha FROM review_jobs j JOIN candidates c ON "
                                           "c.run_id=j.run_id AND c.candidate_id=j.candidate_id WHERE j.run_id=?", (run_id,))}
    assert merged in reviewed


def test_r10_mode_c_integration_failure_asks_who_fixes_and_only_that_lead_reworks(repo):
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": A1}},
                                  "claude_lead#2": {"write": {"src/a/a.py": A2}},
                                  "codex_lead#1": {"write": {"src/b/b.py": B1}}}, check=NOT_BOTH_ONE)
    out = go(repo, run_id)
    assert out["state"] == "needs_decision" and out["outcome"]["parked"] == "integration_checks_failed", out
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    opts = json.loads(q["options"])
    assert {(o.get("effect") or {}).get("fix_task") for o in opts} >= {"T-1", "T-2"}
    pick = next(o["id"] for o in opts if (o.get("effect") or {}).get("fix_task") == "T-1")
    first_merge = conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND task_id='integration'",
                               (run_id,)).fetchone()[0]
    from acceptance import answer
    assert answer(repo, conn, run_id, q["question_id"], {"choice": pick})["outcome"] == "applied"
    out = go(repo, run_id)
    assert out["state"] == "done", out
    roles = per_role(conn, run_id)
    assert roles["claude_lead.implement"] == 2 and roles["codex_lead.implement"] == 1
    assert "INTEGRATION-CHECKS" in prompts(repo, run_id, "T-1")[-1]
    merges = [r[0] for r in conn.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND task_id='integration' "
                                         "ORDER BY seq", (run_id,))]
    assert merges[0] == first_merge and len(merges) == 2 and merges[1] != first_merge
    reviewed = {r[0] for r in conn.execute("SELECT c.candidate_sha FROM review_jobs j JOIN candidates c ON "
                                           "c.run_id=j.run_id AND c.candidate_id=j.candidate_id WHERE j.run_id=?", (run_id,))}
    assert merges[1] in reviewed and first_merge not in reviewed   # the failed merge was never reviewed


def test_r14_mode_c_lead_calls_overlap_in_time(repo):
    run_id, conn = setup_c(repo, {"claude_lead#1": {"write": {"src/a/a.py": A2}, "delay": 1.5},
                                  "codex_lead#1": {"write": {"src/b/b.py": B1}, "delay": 1.5}})
    out = go(repo, run_id)
    assert out["state"] == "done", out
    [win] = events(conn, run_id, "lead_calls_window")
    spans = win["tasks"]
    assert set(spans) == {"T-1", "T-2"} and win["overlap"] is True
    assert max(s["start_s"] for s in spans.values()) < min(s["end_s"] for s in spans.values())
    assert max(s["end_s"] for s in spans.values()) < 2.9               # serial would take >= 3.0 s
    final = events(conn, run_id, "completion_verified")[-1]["candidate_sha"]
    reviewed = conn.execute("SELECT j.scope_id, c.candidate_sha FROM review_jobs j JOIN candidates c ON c.run_id=j.run_id"
                            " AND c.candidate_id=j.candidate_id WHERE j.run_id=?", (run_id,)).fetchall()
    assert sorted(r[0] for r in reviewed) == ["T-1", "T-2"] and {r[1] for r in reviewed} == {final}
