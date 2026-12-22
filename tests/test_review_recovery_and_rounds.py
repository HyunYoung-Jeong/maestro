"""ADR-0027, third code review (F-07 to F-12): a recovery calls no lead, holds every task's commit and survives a
dismissed finding; each review round is judged, continued and reported by the one validation its reviewers got;
damaged evidence is shown to nobody as a result. Fake adapters only, reviewers run in this process."""

import json
import subprocess
import sys

import pytest

from maestro import MaestroError, integration, metrics, reviews, specialists, store

from acceptance import PASS, calls, events, final_sha, single
from test_p7_parallel import A1, B1, setup_c
from test_p8_specialists import claim, doc_out, sha
from test_plan_specialist_jobs import job
from test_review_evidence_integrity import (C_SLOTS, FOUR, LEAD, OUTPUTS, REPRODUCE, commit, held_then_done, item,
                                            packets_of, raw, rec_of, recovering, reviewed, rounds, wt)
from test_review_evidence_roles import (BLIND, DEFECT, INDEP, damaged, edit_results, gap, go, in_process,  # noqa: F401
                                        last_validation, pick, reviewer)
from test_review_loop import V2

SIX = {"max_review_rounds": 6, "max_review_calls": 12}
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


def without(monkeypatch, type_, *keys):
    """Events of `type_` as an older runtime wrote them: without `keys`."""
    real = store.append_event
    monkeypatch.setattr(store, "append_event", lambda conn, run_id, t, payload, *a: real(
        conn, run_id, t, {k: v for k, v in payload.items() if k not in keys} if t == type_ else payload, *a))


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


@pytest.mark.parametrize("fails", [True, False])
def test_a_ready_check_that_ends_after_the_run_parked_records_nothing(repo, reviewer, monkeypatch, fails):
    """Two overlapping `flow ready`: the other one saw the moved worktree first and parked the run."""
    run_id, conn, park = recovering(repo, reviewer, parallel=True)
    set_check(repo, CHECK_B)
    before = len(events(conn, run_id, "task_ready"))
    real, hit = reviews._run_checks, []

    def slow(*a, **kw):
        checks = real(*a, **kw)
        if not hit:
            hit.append(1)
            commit(wt(repo, run_id, "T-2"), "src/b/b.py", "# meanwhile\n")
            assert reviews.hold_recovery(repo.root, store.connect(repo.root / ".maestro"), run_id)
            if fails:
                checks[0] |= {"status": "failed", "exit_code": 1}
        return checks
    monkeypatch.setattr(reviews, "_run_checks", slow)
    with pytest.raises(MaestroError) as e:
        integration.ready(repo.root, conn, run_id, "T-1")
    assert e.value.code == "version_conflict" and len(events(conn, run_id, "task_ready")) == before
    held_then_done(repo, conn, run_id, park, go(repo, run_id), wt(repo, run_id, "T-2"))
    assert calls(conn, run_id, method="implement") == 2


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


# --- F-10: one validation per round ------------------------------------------------------------------------

def switching(repo, reviewer, monkeypatch, plan, parallel=False, reveal=False):
    """A run whose check settings change to plan[n] once round n's (first) review was made."""
    n = []

    def review(packet_dir, prompt):
        r = store.connect(repo.root / ".maestro").execute("SELECT MAX(round) FROM review_jobs").fetchone()[0]
        if r not in n:
            n.append(r)
            if r <= len(plan):
                set_check(repo, plan[r - 1])
        return []
    reviewer(review)
    if parallel:
        return setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": A1}}, "codex_lead": {"write": {"src/b/b.py": B1}}},
                       slots=C_SLOTS, budget=SIX)
    slots = [INDEP, {**BLIND, "phases": ["initial", "reveal"]}] if reveal else [INDEP]
    return single(repo, LEAD, slots=slots, budget={**SIX, "max_review_calls": 18})


def one_record(repo, conn, run_id):
    """{round: the validation its reviewers got}. Every packet of a round shows the same one; the last round's
    is the one that completed the run, under the settings that hold now, and the only one the report cites."""
    root, rows = repo.root, {}
    made = {r["results"]: r for r in conn.execute("SELECT * FROM validations WHERE run_id=? ORDER BY id DESC", (run_id,))}
    for j in conn.execute("SELECT * FROM review_jobs WHERE run_id=? ORDER BY round", (run_id,)):
        packet = json.loads((root / ".maestro/runs" / run_id / "packets" / f"{j['packet_id']}.json").read_text())
        if (shown := item(packet, "evidence/checks.json")) is not None:
            row = next(r for text, r in made.items() if json.loads(text) == json.loads(shown))
            assert rows.setdefault(j["round"], row)["id"] == row["id"], (j["round"], j["phase"])
    last = rows[max(rows)]
    plan = reviews.plan_of(conn, root, store.get_run(conn, run_id))
    assert last["checks_sha256"] == integration.checks_sha(root, plan)
    report = (root / ".maestro/runs" / run_id / "result.md").read_text("utf-8")
    acceptance = report.split("## Acceptance criteria")[1].split("## Validation history")[0]
    assert {r["id"] for r in made.values() if f"validation #{r['id']} " in acceptance} == {last["id"]}
    assert events(conn, run_id, "completion_verified")[0]["validation_id"] == last["id"]
    return rows


@pytest.mark.parametrize("parallel,reveal", [(False, False), (False, True), (True, False)])
def test_settings_that_change_back_complete_on_the_reused_validation(repo, reviewer, monkeypatch, parallel, reveal):
    run_id, conn = switching(repo, reviewer, monkeypatch, [CHECK_B, PASS], parallel, reveal)
    out = go(repo, run_id)
    assert out["state"] == "done", out                       # it was: every round used up on "checks_changed"
    rows = one_record(repo, conn, run_id)
    assert rounds(conn, run_id) == 3 and rows[1]["id"] == rows[3]["id"] != rows[2]["id"]


@pytest.mark.parametrize("parallel", [False, True])
def test_a_round_never_completes_on_a_validation_its_reviewers_did_not_get(repo, reviewer, monkeypatch, parallel):
    run_id, conn = switching(repo, reviewer, monkeypatch, [CHECK_B, PASS, CHECK_B], parallel)
    out = go(repo, run_id)
    assert out["state"] == "done", out
    rows = one_record(repo, conn, run_id)                    # it was: round 3 on PASS, completed with B's record
    assert rounds(conn, run_id) == 4 and rows[4]["id"] == rows[2]["id"]


@pytest.mark.parametrize("plan,ambiguous", [([], False), ([CHECK_B, PASS], True)])
def test_a_round_an_older_runtime_started_names_no_validation(repo, reviewer, monkeypatch, plan, ambiguous):
    run_id, conn = switching(repo, reviewer, monkeypatch, plan)
    with monkeypatch.context() as m:
        without(m, "validation_passed", "validation_id")
        out = go(repo, run_id)
    if not ambiguous:                                        # one settings hash: no doubt which one it was
        assert out["state"] == "done", out
        return
    assert out["decision_reason"] == "evidence_incomplete" and rounds(conn, run_id) >= 2, out
    pick(repo, conn, run_id, out, "retry")
    out = go(repo, run_id)
    assert out["state"] == "done", out


# --- F-11: replicates that ran apart, and complete output lists ----------------------------------------------

def renumbered(checks):
    reps = checks[0]["replicates"]
    reps[1] = {**reps[0], "replicate": 2}
    return checks


def same_log(checks):
    reps = checks[0]["replicates"]
    reps[1] |= {k: reps[0][k] for k in ("log", "log_sha256")}
    return checks


def same_outputs(checks):
    reps = checks[0]["replicates"]
    reps[1] |= {k: reps[0][k] for k in ("outputs_dir", "outputs")}
    return checks


def unlisted(checks):
    c = checks[0]
    for r in [c, *c.get("replicates", [])]:
        r["outputs"] = [o for o in r["outputs"] if o["path"] != "t.csv"]
    return checks


def listed_twice(checks):
    c = checks[0]
    c["outputs"] = c["outputs"] + [c["outputs"][-1]]
    return checks


@pytest.mark.parametrize("change,extra,reason", [
    (renumbered, REPRODUCE, "replicates_not_independent"), (same_log, REPRODUCE, "replicates_not_independent"),
    (same_outputs, REPRODUCE, "replicates_not_independent"), (unlisted, REPRODUCE, "outputs_incomplete"),
    (unlisted, "outputs = true\n", "outputs_incomplete"), (listed_twice, "outputs = true\n", "outputs_incomplete")])
def test_an_older_validation_needs_independent_replicates_and_full_output_lists(repo, reviewer, monkeypatch, change,
                                                                                extra, reason):
    without(monkeypatch, "validation_recorded", "validation_id", "results_sha256")
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, lambda c, r: edit_results(c, r, change), check=OUTPUTS,
                                extra_checks=extra)
    assert out["decision_reason"] == "evidence_incomplete", out
    assert reason in {e["reason"] for e in events(conn, run_id, "decision_required")[0]["evidence"]}
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"


@pytest.mark.parametrize("how", ["renumbered", "unlisted"])
def test_a_detached_record_is_reused_only_for_its_own_complete_files(repo, reviewer, monkeypatch, how):
    ran = []

    def damage(conn, run_id):
        run_dir = repo.root / ".maestro/runs" / run_id
        dirs = [(run_dir / r["log"]).parent for r in rec_of(conn, run_id)["replicates"]]
        recs = [json.loads((d / "record.json").read_text()) for d in dirs]
        new = {**recs[0], "replicate": 2} if how == "renumbered" else unlisted([recs[1]])[0]
        (dirs[1] / "record.json").write_text(json.dumps(new))
        edit_results(conn, run_id, lambda checks: [])        # so that the recovery reads the records
        ran.append(len(list(dirs[0].parent.glob("*/record.json"))))
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, damage, check=OUTPUTS,
                                extra_checks=REPRODUCE + "detached = true\n")
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"
    c = rec_of(conn, run_id)
    assert len({r["log"] for r in c["replicates"]}) == 2 and [len(r["outputs"]) for r in c["replicates"]] == [2, 2]
    here = (repo.root / ".maestro/runs" / run_id / c["log"]).parent.parent
    assert len(list(here.glob("*/record.json"))) == ran[0] + 1   # only the damaged replicate ran again


# --- F-12: damaged results are nobody's results ---------------------------------------------------------------

def inflated(repo, conn, run_id):
    def change(checks):
        checks[0]["metrics"]["score"] = 0.987654
        return checks
    edit_results(conn, run_id, change)


BROKEN = {"metrics": inflated, "half": raw('[{"check": "resume_same_job", "metrics": {"score": 0.987654}'),
          "null": raw("null"), "numbers": raw("[0.987654]"), "blob": raw(b'{"score": 0.987654}'),
          "deep": raw("[" * 100000)}


@pytest.fixture(params=[False, True], ids=["digest", "older"])
def recorded_by(request, monkeypatch):
    if request.param:
        without(monkeypatch, "validation_recorded", "validation_id", "results_sha256")


@pytest.mark.parametrize("name", BROKEN)
def test_a_later_phase_never_gets_damaged_results(repo, reviewer, monkeypatch, recorded_by, name):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP, {**BLIND, "phases": ["initial", "reveal"]}], check=OUTPUTS,
                          extra_checks="outputs = true\n", budget={"max_review_rounds": 2, "max_review_calls": 6})
    real, hit = reviews.schedule_phase, []

    def schedule(root, c, *a):
        if not hit:
            hit.append(1)
            BROKEN[name](repo, conn, run_id)
        return real(root, c, *a)
    monkeypatch.setattr(reviews, "schedule_phase", schedule)
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out
    initial, reveal = packets_of(repo, conn, run_id, "R-2")
    assert item(initial, "evidence/checks.json") is None     # still blind
    [shown] = json.loads(item(reveal, "evidence/checks.json"))
    assert "987654" not in json.dumps(shown) and "metrics" not in shown
    assert shown["status"] == "not_run" and shown["problems"], shown
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"


@pytest.mark.parametrize("name", BROKEN)
def test_specialists_and_the_report_never_show_damaged_results(repo, reviewer, recorded_by, name):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP], check=OUTPUTS, extra_checks="outputs = true\n", budget=FOUR)
    assert go(repo, run_id)["state"] == "done"
    show = lambda: json.loads(specialists._resolve(  # noqa: E731
        repo.root, conn, store.get_run(conn, run_id), "task:T-1")[1])["validation"]
    path = repo.root / ".maestro/runs" / run_id / "result.md"
    metrics.write(repo.root, conn, run_id)
    assert show()["passed"] is True and '"score": 0.5' in json.dumps(show()) and "damaged" not in show()
    assert '{"score": 0.5}' in path.read_text() and "damaged" not in path.read_text()
    BROKEN[name](repo, conn, run_id)
    v = show()
    assert v["passed"] is None and v["results"] == [] and v["damaged"] and "987654" not in json.dumps(v)
    metrics.write(repo.root, conn, run_id)
    report = path.read_text("utf-8")
    assert "987654" not in report and "damaged" in report.split("## Acceptance criteria")[1].split("##")[0]
    assert "damaged" in report.split("## Validation history")[1].split("##")[0]


@pytest.mark.parametrize("damage", [False, True])
def test_a_required_document_on_task_evidence_survives_a_restart(repo, reviewer, monkeypatch, damage):
    """Mode C: a new process (no digest known yet) judges the gate, inside the completing transaction and for the
    report. Intact files keep the document current; a changed one still makes it stale."""
    reviewer(lambda packet_dir, prompt: [])
    code, orig = "task:T-1:src/a/a.py", repo.json_file
    docs = [job("S-1", "document", depends_on=["T-1"], inputs=["task:T-1", code], required=True, when="after_tasks",
                budget=3)]
    monkeypatch.setattr(repo, "json_file", lambda name, **kw: {
        **orig(name, **kw), **({"specialist_jobs": docs} if name.startswith("plan") else {})})
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": A1}}, "codex_lead": {"write": {"src/b/b.py": B1}},
                                  "academic_writer": doc_out([claim(code, sha(A1))])}, slots=C_SLOTS, budget=FOUR)
    real, hit = reviews.respond, []

    def restarted(*a):
        if damage and not hit:
            hit.append(1)
            row = conn.execute("SELECT results FROM validations WHERE run_id=? AND candidate_id=(SELECT candidate_id FROM"
                               " candidates WHERE run_id=? AND task_id='T-1')", (run_id, run_id)).fetchone()
            (repo.root / ".maestro/runs" / run_id / json.loads(row[0])[0]["log"]).write_text("changed")
        reviews._DIGESTS.clear()
        return real(*a)
    monkeypatch.setattr(reviews, "respond", restarted)
    out = go(repo, run_id)
    assert out["state"] == ("responding" if damage else "done"), out
    reviews._DIGESTS.clear()
    metrics.write(repo.root, conn, run_id)
    row = next(line for line in (repo.root / ".maestro/runs" / run_id / "result.md").read_text("utf-8").splitlines()
               if line.startswith("| S-1 "))
    assert ("stale" in row) is damage and ("passed" in row) is not damage, row


def test_finders_own_file_among_the_outputs_is_no_damage(repo, reviewer, monkeypatch):
    def look(conn, run_id):
        d = repo.root / ".maestro/runs" / run_id / rec_of(conn, run_id)["outputs_dir"]
        (d / ".DS_Store").write_text("x")
    _, _, out = damaged(repo, reviewer, monkeypatch, look, check=OUTPUTS, extra_checks="outputs = true\n")
    assert out["state"] == "done", out


def test_a_row_marked_failed_does_not_get_its_values_shown_as_passed(repo, reviewer):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP], budget=FOUR)
    assert go(repo, run_id)["state"] == "done"
    val = last_validation(conn, run_id)
    conn.execute("UPDATE validations SET passed=0 WHERE id=?", (val["id"],))
    plan = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))
    shown = reviews.evidence_shown(repo.root, conn, run_id, plan, final_sha(conn, run_id, "T-1"), last_validation(conn, run_id))
    assert shown == ([], [{"reason": "not_passed"}])


def test_damaged_results_of_a_failed_check_do_not_stop_the_lead_prompt(repo, reviewer):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, LEAD, slots=[INDEP], budget=FOUR, check=[sys.executable, "-c", "raise SystemExit(1)"])
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    assert reviews.request_review(repo.root, conn, run_id)["reason"] == "checks_not_passed"
    run = store.get_run(conn, run_id)
    assert reviews._check_finding(repo.root, conn, run, "T-1")["id"] == "CHECKS"
    conn.execute("UPDATE validations SET results='{' WHERE id=?", (last_validation(conn, run_id)["id"],))
    assert reviews._check_finding(repo.root, conn, run, "T-1") is None
