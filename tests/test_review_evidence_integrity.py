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


# --- F-02: incomplete, contradictory or unreadable evidence -----------------------------------------------

def one(change):
    """Edit the first check's record in place."""
    def edit(checks):
        change(checks[0])
        return checks
    return lambda repo, conn, run_id: edit_results(conn, run_id, edit)


def raw(text):
    return lambda repo, conn, run_id: conn.execute("UPDATE validations SET results=? WHERE id=?",
                                                   (text, last_validation(conn, run_id)["id"]))


def rec_of(conn, run_id):
    return json.loads(last_validation(conn, run_id)["results"])[0]


def swap_metrics(repo, conn, run_id):
    """metrics.json replaced together with its recorded digest: only the values recorded elsewhere tell."""
    from maestro.artifacts import sha256
    data = b'{"score": 0.51}'
    r = rec_of(conn, run_id)["replicates"][1]
    (repo.root / ".maestro/runs" / run_id / r["outputs_dir"] / "metrics.json").write_bytes(data)

    def change(c):
        for o in c["replicates"][1]["outputs"]:
            if o["path"] == "metrics.json":
                o.update(sha256=sha256(data), bytes=len(data))
    one(change)(repo, conn, run_id)


def lock_log(repo, conn, run_id):
    (repo.root / ".maestro/runs" / run_id / rec_of(conn, run_id)["log"]).chmod(0)


DAMAGE = {
    "replicate_dropped": (one(lambda c: c["replicates"].pop()), "replicates_incomplete"),
    "replicates_gone": (one(lambda c: c.pop("replicates")), "replicates_incomplete"),
    "replicate_twice": (one(lambda c: c["replicates"].__setitem__(1, c["replicates"][0])), "replicates_incomplete"),
    "replicate_failed": (one(lambda c: c["replicates"][1].update(status="failed")), "not_passed"),
    "replicate_exit_code": (one(lambda c: c["replicates"][1].update(exit_code=3)), "exit_code"),
    "replicate_no_exit_code": (one(lambda c: c["replicates"][1].pop("exit_code")), "exit_code"),
    "exit_code": (one(lambda c: c.update(exit_code=1)), "exit_code"),
    "no_status": (one(lambda c: c.pop("status")), "not_passed"),
    "no_sha": (one(lambda c: c.pop("candidate_sha")), "candidate_sha_mismatch"),
    "metrics_value": (one(lambda c: c["metrics"].update(score=0.9)), "metrics_mismatch"),
    "metrics_gone": (one(lambda c: c.pop("metrics")), "metrics_mismatch"),
    "metrics_file": (swap_metrics, "reproduction_mismatch"),
    "reproduction_gone": (one(lambda c: c.pop("reproduction")), "reproduction_mismatch"),
    "reproduction_not_ok": (one(lambda c: c["reproduction"][0].update(ok=False)), "reproduction_mismatch"),
    "log_name_gone": (one(lambda c: c["replicates"][1].pop("log")), "log_unrecorded"),
    "log_digest_gone": (one(lambda c: c["replicates"][1].pop("log_sha256")), "log_unrecorded"),
    "outputs_gone": (one(lambda c: c["replicates"][1].pop("outputs")), "output_unrecorded"),
    "outputs_dir_gone": (one(lambda c: c["replicates"][1].pop("outputs_dir")), "output_unrecorded"),
    "output_digest_gone": (one(lambda c: c["replicates"][1]["outputs"][1].pop("sha256")), "output_unrecorded"),
    "output_entry_gone": (one(lambda c: c["replicates"][1]["outputs"].pop()), "record_changed"),
    "log_outside": (one(lambda c: c["replicates"][1].update(log="../../../orchestration/config.toml")), "log_missing"),
    "log_unreadable": (lock_log, "log_unreadable"),
    "wrong_types": (one(lambda c: c.update(replicates=[1, None])), "replicates_incomplete"),
    "not_json": (raw('[{"check": '), "record_invalid"),
    "not_a_list": (raw('"passed"'), "record_invalid"),
    "null_check": (raw("[null]"), "record_invalid"),
    "blob": (raw(b"\xff\x00"), "record_invalid"),
    "check_id_type": (one(lambda c: c.update(check=["resume_same_job"])), "record_invalid"),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_evidence_that_does_not_hold_together_blocks_completion(repo, reviewer, monkeypatch, name):
    damage, reason = DAMAGE[name]
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, lambda c, r: damage(repo, c, r), check=OUTPUTS,
                                extra_checks=REPRODUCE)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "evidence_incomplete", out
    [park] = events(conn, run_id, "decision_required")
    assert reason in [p["reason"] for p in park["evidence"]], park["evidence"]
    assert (repo.root / ".maestro/runs" / run_id / "result.md").is_file()       # the reports survive the damage too
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done" and calls(conn, run_id, "claude_lead") == 1


def test_an_unreadable_record_of_a_detached_check_is_made_again(repo, reviewer, monkeypatch):
    def damage(conn, run_id):
        d = (repo.root / ".maestro/runs" / run_id / rec_of(conn, run_id)["log"]).parent
        (d / "record.json").write_text('{"status": "pas')
        (d / "check.log").unlink()
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, damage, check=OUTPUTS,
                                extra_checks="outputs = true\ndetached = true\n")
    assert out["decision_reason"] == "evidence_incomplete", out
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"


def test_an_unreadable_record_does_not_break_a_later_phase(repo):
    """The reveal packet is built from the recorded checks: it says there are none, and completion blocks."""
    run_id, conn = single(repo, {**LEAD, "codex_reviewer": {"findings": []}, "codex_reviewer#3": {"verdicts": []}},
                          slots=[INDEP, {**BLIND, "phases": ["initial", "reveal"]}],
                          budget={"max_review_rounds": 1, "max_review_calls": 3})
    real = reviews.schedule_phase

    def schedule(root, c, *a):
        raw("{")(repo, conn, run_id)
        return real(root, c, *a)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(reviews, "schedule_phase", schedule)
        out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out


@pytest.mark.parametrize("extra", ["", REPRODUCE])
def test_records_of_released_runtimes_still_complete(repo, reviewer, monkeypatch, extra):
    """What v0.5.0 to v0.6.1 recorded: every field this check needs, and no digest of the results."""
    real = store.append_event
    monkeypatch.setattr(store, "append_event", lambda conn, run_id, type_, payload, *a: real(
        conn, run_id, type_, {k: payload[k] for k in ("candidate_id", "passed", "checks")}
        if type_ == "validation_recorded" else payload, *a))

    def as_released(conn, run_id):
        c = rec_of(conn, run_id)
        assert set(c) <= {"check", "candidate_sha", "command", "status", "exit_code", "duration_s", "log", "log_sha256",
                          "outputs_dir", "outputs", "metrics", "replicate", "replicates", "reproduction"}
    _, _, out = damaged(repo, reviewer, monkeypatch, as_released, check=OUTPUTS if extra else PASS, extra_checks=extra)
    assert out["state"] == "done", out


# --- F-03: a recovery is for one candidate ------------------------------------------------------------------

def rounds(conn, run_id):
    return conn.execute("SELECT MAX(round) FROM review_jobs WHERE run_id=?", (run_id,)).fetchone()[0]


def reviewed(conn, run_id):
    return {r[0] for r in conn.execute("SELECT candidate_id FROM review_jobs WHERE run_id=?", (run_id,))}


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("by", ["question", "file"])
def test_a_changed_worktree_stops_an_approved_recovery(repo, reviewer, when, by):
    run_id, conn, out = parked_gap(repo, reviewer)
    [park] = events(conn, run_id, "decision_required")
    assert park["candidate_sha"] == final_sha(conn, run_id, "T-1") and park["candidate_id"]
    tree = wt(repo, run_id)

    def approve(out, n=0):
        if by == "question":
            pick(repo, conn, run_id, out, "retry")
        else:
            reviews.decide_run(repo.root, conn, run_id, {"decision": f"recovered {n}"})
    if when == "before":
        commit(tree, "src/resume.py", V2 + "# other\n")
    approve(out)
    if when == "after":
        commit(tree, "src/resume.py", V2 + "# other\n")
    out = go(repo, run_id)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "evidence_incomplete", out
    assert rounds(conn, run_id) == 1 and calls(conn, run_id, "claude_lead") == 1     # nothing went on by itself
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    assert park["candidate_sha"][:12] in q["text"]                                   # which commit to restore
    undo(tree)
    approve(out, 1)
    assert go(repo, run_id)["state"] == "done" and rounds(conn, run_id) == 2
    assert reviewed(conn, run_id) == {park["candidate_id"]}


def test_a_dismissal_does_not_carry_over_to_a_changed_worktree(repo, reviewer):
    run_id, conn, out = parked_gap(repo, reviewer)
    commit(wt(repo, run_id), "src/resume.py", V2 + "# other\n")
    pick(repo, conn, run_id, out, "dismiss_findings")
    assert state(conn, run_id) == "needs_decision" and rounds(conn, run_id) == 1
    assert not events(conn, run_id, "findings_dismissed")


def test_a_commit_that_lands_while_the_candidate_is_frozen_is_not_reviewed(repo, reviewer, monkeypatch):
    run_id, conn, out = parked_gap(repo, reviewer)
    pick(repo, conn, run_id, out, "retry")
    real = workspace.freeze_candidate

    def freeze(*a, **kw):
        commit(wt(repo, run_id), "src/resume.py", V2 + "# late\n")
        return real(*a, **kw)
    monkeypatch.setattr(workspace, "freeze_candidate", freeze)
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete" and out["state"] == "needs_decision", out
    assert rounds(conn, run_id) == 1


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("task,rel", [("T-2", "src/b/b.py"), ("integration", "src/a/a.py")])
def test_parallel_recovery_is_pinned_too(repo, reviewer, when, task, rel):
    slots = [INDEP, {**INDEP, "slot_id": "R-2", "scope_id": "T-2", "reviewer": "claude"}]
    run_id, conn, out = parked_gap(repo, reviewer, slots=slots, setup=setup_c, scenario={
        "claude_lead": {"write": {"src/a/a.py": A1}}, "codex_lead": {"write": {"src/b/b.py": B1}}})
    [park] = events(conn, run_id, "decision_required")
    assert park["candidate_sha"] == final_sha(conn, run_id, "integration")
    tree = wt(repo, run_id, task)
    if when == "before":
        commit(tree, rel, "# other\n")
    pick(repo, conn, run_id, out, "retry")
    if when == "after":
        commit(tree, rel, "# other\n")
    out = go(repo, run_id)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "evidence_incomplete", out
    assert rounds(conn, run_id) == 1
    undo(tree)
    pick(repo, conn, run_id, out, "retry")
    out = go(repo, run_id)
    assert out["state"] == "done" and rounds(conn, run_id) == 2, out
    assert reviewed(conn, run_id) == {park["candidate_id"]} and calls(conn, run_id, method="implement") == 2


def test_a_recovery_whose_check_now_fails_goes_to_the_lead_as_usual(repo, reviewer, monkeypatch):
    """The pin holds until the runtime itself has a reason for another candidate."""
    flag = repo.root.parent / "fail-v2"
    check = [sys.executable, "-c", f"import os,sys; sys.exit(os.path.exists({str(flag)!r}) and "
             "'again' not in open('src/resume.py').read())"]

    def damage(conn, run_id):
        log_of(repo, conn, run_id).unlink()
        flag.write_text("")
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, damage, check=check)
    repo.write("orchestration/scenario.json", json.dumps({"claude_lead": {"write": {"src/resume.py": V2 + "# again\n"}}}))
    pick(repo, conn, run_id, out, "retry")
    out = go(repo, run_id)
    assert out["state"] == "done" and calls(conn, run_id, "claude_lead") == 2, out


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


# --- F-05: big files are hashed, outside the write lock ---------------------------------------------------------

BIG = 9 * 1024 * 1024
BIG_OUTPUT = [sys.executable, "-c", f"import os; p=os.path.join(os.environ['MAESTRO_OUTPUT_DIR'],'big.bin'); "
              f"open(p,'wb').write(bytes({BIG}))"]
BIG_LOG = [sys.executable, "-c", f"import sys; sys.stdout.write('x' * {BIG})"]


def flip(path):
    """One byte changed: same size, and the modification time put back."""
    st = path.stat()
    with path.open("r+b") as f:
        f.seek(BIG // 2)
        f.write(b"!")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


@pytest.mark.parametrize("check,extra,kind", [(BIG_OUTPUT, "outputs = true\n", "output"), (BIG_LOG, "", "log")])
def test_a_same_size_change_of_a_big_file_is_found(repo, reviewer, monkeypatch, check, extra, kind):
    def damage(conn, run_id):
        c = rec_of(conn, run_id)
        flip(repo.root / ".maestro/runs" / run_id / (f"{c['outputs_dir']}/big.bin" if kind == "output" else c["log"]))
    _, conn, out = damaged(repo, reviewer, monkeypatch, damage, check=check, extra_checks=extra)
    assert out["decision_reason"] == "evidence_incomplete", out
    [park] = events(conn, out["run_id"], "decision_required")
    assert f"{kind}_changed" in [p["reason"] for p in park["evidence"]]


@pytest.mark.parametrize("finish", ["respond", "decide", "answer"])
def test_evidence_is_hashed_without_the_write_lock(repo, reviewer, monkeypatch, finish):
    """While a file is read, another connection can write; and the bytes are read before the deciding tx."""
    read, real = [], data_registry._file_sha

    def file_sha(p, cache, *a, **kw):
        n = len(cache)
        out = real(p, cache, *a, **kw)
        if len(cache) > n and "validations" in str(p):       # a miss: its bytes were read
            read.append(p.name)
            other = sqlite3.connect(repo.root / ".maestro/state.sqlite3", timeout=0, isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            other.close()
        return out
    monkeypatch.setattr(data_registry, "_file_sha", file_sha)
    if finish == "respond":
        reviewer(lambda packet_dir, prompt: [])
        run_id, conn = single(repo, LEAD, slots=[INDEP], budget=BUDGET, check=BIG_OUTPUT, extra_checks="outputs = true\n")
        assert go(repo, run_id)["state"] == "done"
    else:
        run_id, conn, out = parked_gap(repo, reviewer, check=BIG_OUTPUT, extra_checks="outputs = true\n")
        reviews._DIGESTS.clear()                             # as another process would answer
        read.clear()
        if finish == "answer":
            pick(repo, conn, run_id, out, "dismiss_findings")
            assert state(conn, run_id) == "done"
        else:
            reviews.decide_run(repo.root, conn, run_id, {"decision": "recovered"})
            assert state(conn, run_id) == "implementing"
    assert "big.bin" in read


def test_a_file_that_changes_after_it_was_hashed_is_not_trusted(repo, reviewer, monkeypatch):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP], budget=BUDGET, check=BIG_OUTPUT, extra_checks="outputs = true\n")
    real = reviews._evaluate

    def late(c, root, rid, **kw):                            # inside the tx, after the evidence was hashed
        if store.get_run(c, rid)["state"] == "responding":
            flip(next((root / ".maestro/runs" / rid / "validations").rglob("big.bin")))
        return real(c, root, rid, **kw)
    monkeypatch.setattr(reviews, "_evaluate", late)
    assert go(repo, run_id)["decision_reason"] == "evidence_incomplete"
