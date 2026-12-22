"""ADR-0027: what a blind reviewer may complain about, and defects apart from missing evidence.

The replay is an anonymised, synthetic copy of a real run: the checks passed, the blind (L0) reviewer never
got their results by design, reported that as a major finding every round and used up the review budget.
Fake adapters only; review workers run in this process."""

import json
import sys

import pytest

from maestro import MaestroError, drive as drive_mod, integration, metrics, prompts, questions, review_routing, reviews, store
from maestro.adapters import FakeAdapter
from maestro.adapters.base import check_payload

from acceptance import answer, calls, events, prompts as lead_prompts, single, state
from test_p7_parallel import A1, B1, setup_c
from test_review_loop import FINDING, V1, V2

INDEP = {"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
         "required": True, "phases": ["initial"]}
BLIND = {**INDEP, "slot_id": "R-2", "mode": "blind", "level": "L0"}
BUDGET = {"max_review_rounds": 2, "max_review_calls": 4}
DEFECT = {**FINDING, "severity": "major"}
GAP = {**FINDING, "id": "F-02", "severity": "major", "location": "evidence/", "condition": "reading the packet",
       "expected": "the results of the registered checks", "observed": "no results in the packet",
       "evidence": "the packet lists no evidence/ file", "verify": "look for evidence/checks.json"}


@pytest.fixture(autouse=True)
def in_process(monkeypatch):
    """Review workers run in this process, so a test can play the reviewer."""
    monkeypatch.setattr(reviews, "spawn", lambda root, conn, run_id, job_id: reviews.run_job(
        root, store.connect(root / ".maestro"), run_id, job_id) and 0)


@pytest.fixture
def reviewer(monkeypatch):
    """reviewer(fn): fn(packet_dir, prompt) -> findings for every review call. A gap keeps its `kind` only if
    the output contract it was given has one, so the same reviewer runs against an older runtime too."""
    seen = []

    def install(fn):
        def review(self, packet_dir, schema, role_cfg, budget, *, prompt, out_dir, job_id, attempt_id=None):
            res, _ = self._step("review", role_cfg, job_id, budget, attempt_id, packet_dir)
            seen.append(prompt)
            text = schema.read_text("utf-8")
            payload = {"findings": fn(packet_dir, prompt)}
            if '"kind"' in text:
                payload["findings"] = [{"kind": "defect", **f} for f in payload["findings"]]
            else:
                payload["findings"] = [{k: v for k, v in f.items() if k != "kind"} for f in payload["findings"]]
            if '"verdicts"' in text:
                payload["verdicts"] = []
            return check_payload(res, payload, schema)
        monkeypatch.setattr(FakeAdapter, "review", review)
        return seen
    return install


def gap(**kw):
    return {**GAP, "kind": "missing_evidence", **kw}


def go(repo, run_id, **kw):
    return drive_mod.drive(repo.root, store.connect(repo.root / ".maestro"), run_id, **kw)


def replay(packet_dir, prompt):
    """The reviewer of the incident: a real defect while it is there, and always the missing results."""
    found = [DEFECT] if "restart" in (packet_dir / "candidate/files/src/resume.py").read_text() else []
    return found + ([] if (packet_dir / "evidence/checks.json").exists() else [gap()])


def fixing_lead():
    return {"claude_lead#1": {"write": {"src/resume.py": V1}}, "claude_lead#2": {"write": {"src/resume.py": V2}},
            "claude_lead#3": {"write": {"src/resume.py": V2 + "# again\n"}}}


def last_validation(conn, run_id):
    return conn.execute("SELECT * FROM validations WHERE run_id=? AND passed IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (run_id,)).fetchone()


def edit_results(conn, run_id, change):
    """Rewrite the recorded results of the last validation, as a damaged state DB would hold them."""
    row = last_validation(conn, run_id)
    checks = change(json.loads(row["results"]))
    conn.execute("UPDATE validations SET results=? WHERE id=?", (json.dumps(checks), row["id"]))


# --- the incident ----------------------------------------------------------------------------------

def test_replay_a_blind_reviewer_without_the_check_results_does_not_use_up_the_budget(repo, reviewer):
    reviewer(replay)
    run_id, conn = single(repo, fixing_lead(), slots=[INDEP, BLIND], budget=BUDGET)
    out = go(repo, run_id)
    assert out["state"] == "done", out                      # before ADR-0027: review_budget_exhausted
    assert calls(conn, run_id, "claude_lead") == 2          # one fix call, for the real defect
    assert calls(conn, run_id, "codex_reviewer") == 4       # two rounds of two reviewers: no call more than planned
    fix = lead_prompts(repo, run_id)[1]
    assert "F-01 [major]" in fix and "F-02" not in fix       # the lead is never asked for withheld evidence
    m = metrics.compute(repo.root, conn, run_id)
    assert m["review_effect"]["findings"]["by_kind"] == {"defect": 2, "missing_evidence": 2}
    report = (repo.root / ".maestro" / "runs" / run_id / "result.md").read_text("utf-8")
    assert "missing_evidence" in report                      # recorded and shown, not hidden


@pytest.mark.parametrize("observed", ["the parser drops the last row", "README claims 0.9; no file supports it",
                                      "the test asserts nothing", "no evidence that the check could ever fail"])
def test_a_defect_a_blind_reviewer_reports_still_needs_a_fix(repo, reviewer, observed):
    """By its kind only: whatever words the finding uses, evidence included."""
    def blind_only(packet_dir, prompt):
        return [] if (packet_dir / "evidence/checks.json").exists() else [{**DEFECT, "observed": observed}]
    reviewer(blind_only)
    run_id, conn = single(repo, fixing_lead(), slots=[INDEP, BLIND], budget=BUDGET)
    out = go(repo, run_id)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "review_budget_exhausted"
    assert calls(conn, run_id, "claude_lead") == 2 and observed in lead_prompts(repo, run_id)[1]


def test_isolation_is_unchanged_and_each_role_is_told_what_it_has(repo, reviewer):
    seen = reviewer(lambda packet_dir, prompt: [])
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=[INDEP, BLIND], budget=BUDGET)
    assert go(repo, run_id)["state"] == "done"
    pk = {r["review_slot_id"]: prompts and json.loads((repo.root / ".maestro/runs" / run_id / "packets" /
                                                       f"{r['packet_id']}.json").read_text())
          for r in conn.execute("SELECT * FROM review_jobs WHERE run_id=?", (run_id,))}
    has = {s: any(i["path"].startswith("evidence/") for i in p["items"]) for s, p in pk.items()}
    assert has == {"R-1": True, "R-2": False}
    assert {"ref": "evidence:checks.json", "reason": "not_in_level"}.items() <= next(
        e for e in pk["R-2"]["excluded"] if e["ref"] == "evidence:checks.json").items()
    [aware] = [p for p in seen if "evidence/checks.json" in p]
    [blind] = [p for p in seen if p != aware]
    assert "evidence/ holds" in aware and "blind review" not in aware
    assert "evidence/ holds" not in blind and "blind review" in blind
    assert "passed" not in blind.replace("cannot see whether the checks passed", "")   # the outcome is not told
    for still in ("verification logic", "claims", "tests too weak"):
        assert still in blind


# --- evidence a reviewer should have had -------------------------------------------------------------

def gap_run(repo, reviewer, budget=BUDGET, fn=None):
    """The aware (L1) reviewer reports missing evidence once."""
    left = [1]

    def once(packet_dir, prompt):
        return [gap()] if left and left.pop() else []
    reviewer(fn or once)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=[INDEP], budget=budget)
    return run_id, conn, go(repo, run_id)


def pick(repo, conn, run_id, out, template):
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    opts = {o.get("template"): o["id"] for o in json.loads(q["options"])}
    assert answer(repo, conn, run_id, q["question_id"], {"choice": opts[template]})["outcome"] == "applied"
    return opts


def test_a_gap_of_an_aware_reviewer_blocks_completion_and_asks_a_person(repo, reviewer):
    run_id, conn, out = gap_run(repo, reviewer)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "evidence_incomplete"
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    assert "근거" in q["text"] and "F-02" in q["text"]
    assert calls(conn, run_id, "claude_lead") == 1           # not the lead's to fix: no rework call
    opts = pick(repo, conn, run_id, out, "retry")
    assert set(opts) == {"retry", "dismiss_findings", "hold"}
    assert go(repo, run_id)["state"] == "done"              # reviewed again, nothing missing
    assert calls(conn, run_id, "claude_lead") == 1 and calls(conn, run_id, "codex_reviewer") == 2


def test_a_person_may_dismiss_a_gap_without_another_call(repo, reviewer):
    run_id, conn, out = gap_run(repo, reviewer)
    pick(repo, conn, run_id, out, "dismiss_findings")
    assert state(conn, run_id) == "done" and calls(conn, run_id, "codex_reviewer") == 1


def test_at_the_round_limit_recovery_is_offered_with_the_extra_round_it_needs(repo, reviewer):
    run_id, conn, out = gap_run(repo, reviewer, budget={"max_review_rounds": 1, "max_review_calls": 1})
    opts = pick(repo, conn, run_id, out, "extra_review_round")
    assert set(opts) == {"extra_review_round", "dismiss_findings", "hold"}
    assert go(repo, run_id)["state"] == "done" and calls(conn, run_id, "claude_lead") == 1


def test_a_decision_file_recovers_too(repo, reviewer):
    run_id, conn, out = gap_run(repo, reviewer)
    reviews.decide_run(repo.root, conn, run_id, {"decision": "recovered"})
    assert go(repo, run_id)["state"] == "done"


def test_a_minor_gap_changes_nothing(repo, reviewer):
    run_id, conn, out = gap_run(repo, reviewer, fn=lambda d, p: [gap(severity="minor")])
    assert out["state"] == "done"


# --- evidence the runtime itself can check -------------------------------------------------------------

def damaged(repo, reviewer, monkeypatch, damage, **kw):
    """Drive a clean run and damage its recorded evidence after the review, before completion."""
    reviewer(lambda packet_dir, prompt: [])
    real, hit = reviews.respond, []

    def respond(root, conn, run_id, doc):
        if not hit:
            hit.append(1)
            damage(conn, run_id)
        return real(root, conn, run_id, doc)
    monkeypatch.setattr(reviews, "respond", respond)
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": V2}}}, slots=[INDEP], budget=BUDGET, **kw)
    return run_id, conn, go(repo, run_id)


def log_of(repo, conn, run_id):
    return repo.root / ".maestro/runs" / run_id / json.loads(last_validation(conn, run_id)["results"])[0]["log"]


@pytest.mark.parametrize("name,reason", [
    ("log_missing", "log_missing"), ("log_changed", "log_changed"), ("sha", "candidate_sha_mismatch"),
    ("no_results", "check_missing"), ("no_row", "no_validation"), ("failed", "not_passed")])
def test_missing_or_damaged_evidence_blocks_completion_and_recovery_reruns_the_checks(repo, reviewer, monkeypatch,
                                                                                    name, reason):
    def damage(conn, run_id):
        if name == "log_missing":
            log_of(repo, conn, run_id).unlink()
        elif name == "log_changed":
            log_of(repo, conn, run_id).write_text("other\n")
        elif name == "sha":
            edit_results(conn, run_id, lambda cs: [{**c, "candidate_sha": "0" * 40} for c in cs])
        elif name == "no_results":
            edit_results(conn, run_id, lambda cs: [])
        elif name == "no_row":
            conn.execute("DELETE FROM validations WHERE run_id=?", (run_id,))
        else:
            edit_results(conn, run_id, lambda cs: [{**c, "status": "failed"} for c in cs])
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, damage)
    assert out["state"] == "needs_decision" and out["decision_reason"] == "evidence_incomplete", out
    [park] = events(conn, run_id, "decision_required")
    assert reason in [p["reason"] for p in park["evidence"]]
    q = questions._q(conn, run_id, out["outcome"]["question_id"])
    assert reason in q["text"]
    n = len(events(conn, run_id, "validation_recorded"))
    opts = pick(repo, conn, run_id, out, "retry")
    assert "dismiss_findings" not in opts                    # damage is a fact, not an opinion to overrule
    assert go(repo, run_id)["state"] == "done"
    assert len(events(conn, run_id, "validation_recorded")) == n + 1      # the bad record was not reused
    assert calls(conn, run_id, "claude_lead") == 1


OUTPUTS = [sys.executable, "-c", "import json,os,pathlib as p; d=p.Path(os.environ['MAESTRO_OUTPUT_DIR']); "
           "(d/'metrics.json').write_text(json.dumps({'score': 0.5})); (d/'t.csv').write_text('a,b')"]


@pytest.mark.parametrize("extra,victim,text", [
    ("outputs = true\n", "metrics.json", '{"score": 0.9}'), ("outputs = true\n", "t.csv", None),
    ("outputs = true\nreproduce = {runs = 2}\n", "metrics.json", None),
    ("outputs = true\ndetached = true\n", "metrics.json", '{"score": 0.9}')])
def test_damaged_outputs_block_completion_too(repo, reviewer, monkeypatch, extra, victim, text):
    def damage(conn, run_id):
        rec = json.loads(last_validation(conn, run_id)["results"])[0]
        rec = rec.get("replicates", [rec])[-1]
        p = repo.root / ".maestro/runs" / run_id / rec["outputs_dir"] / victim
        p.unlink() if text is None else p.write_text(text)
    run_id, conn, out = damaged(repo, reviewer, monkeypatch, damage, check=OUTPUTS, extra_checks=extra)
    assert out["decision_reason"] == "evidence_incomplete", out
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done"              # a detached check's damaged record is not reused either


def test_records_without_digests_from_older_runs_still_complete(repo, reviewer, monkeypatch):
    def damage(conn, run_id):
        edit_results(conn, run_id, lambda cs: [{k: c[k] for k in ("check", "status", "exit_code", "log")} for c in cs])
    _, _, out = damaged(repo, reviewer, monkeypatch, damage)
    assert out["state"] == "done"


# --- compatibility, later phases, parallel mode ---------------------------------------------------------

def test_a_stored_finding_without_a_kind_is_a_defect(repo, reviewer, monkeypatch):
    """A round reviewed by an older runtime: its findings keep their old meaning."""
    reviewer(lambda packet_dir, prompt: [DEFECT])
    run_id, conn = single(repo, fixing_lead(), slots=[INDEP], budget=BUDGET)
    real = reviews._result

    def old(conn, root, j):
        doc = real(conn, root, j)
        return {**doc, "findings": [{k: v for k, v in f.items() if k != "kind"} for f in doc["findings"]]}
    monkeypatch.setattr(reviews, "_result", old)
    out = go(repo, run_id)
    assert out["decision_reason"] == "review_budget_exhausted" and calls(conn, run_id, "claude_lead") == 2


@pytest.mark.parametrize("verdict,end", [("retracted", "done"), ("confirmed", "needs_decision")])
def test_a_reveal_with_the_evidence_settles_the_gap_of_the_blind_phase(repo, verdict, end):
    blind = {**BLIND, "phases": ["initial", "reveal"]}
    run_id, conn = single(repo, {
        "claude_lead": {"write": {"src/resume.py": V2}}, "codex_reviewer#1": {"findings": []},
        "codex_reviewer#2": {"findings": [gap()]},
        "codex_reviewer#3": {"verdicts": [{"ref": "R-2/initial/F-02", "verdict": verdict, "grounds": "evidence/"}]}},
        slots=[INDEP, blind], budget={"max_review_rounds": 1, "max_review_calls": 3})
    out = go(repo, run_id)
    assert out["state"] == end, out
    assert out["decision_reason"] == (None if end == "done" else "evidence_incomplete")


@pytest.mark.parametrize("blind", [True, False])
def test_parallel_mode_tells_a_withheld_gap_from_a_real_one(repo, reviewer, blind):
    def fn(packet_dir, prompt):
        withheld = not (packet_dir / "evidence/checks.json").exists()
        return [gap()] if withheld == blind else []
    reviewer(fn)
    slots = [INDEP, {**INDEP, "slot_id": "R-2", "scope_id": "T-2", "reviewer": "claude"}, {**BLIND, "slot_id": "R-3"}]
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": A1}}, "codex_lead": {"write": {"src/b/b.py": B1}}},
                           slots=slots, budget={"max_review_rounds": 1, "max_review_calls": 3})
    out = go(repo, run_id)
    assert (out["state"], out["decision_reason"]) == (("done", None) if blind else
                                                      ("needs_decision", "evidence_incomplete")), out
    assert calls(conn, run_id, method="implement") == 2 and calls(conn, run_id, method="review") == 3


def test_parallel_mode_blocks_on_a_damaged_integration_log(repo, reviewer, monkeypatch):
    reviewer(lambda packet_dir, prompt: [])
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": A1}}, "codex_lead": {"write": {"src/b/b.py": B1}}})
    real = reviews.respond

    def respond(root, conn_, run_id_, doc):
        log_of(repo, conn, run_id).write_text("other\n")
        return real(root, conn_, run_id_, doc)
    monkeypatch.setattr(reviews, "respond", respond)
    out = go(repo, run_id)
    assert out["decision_reason"] == "evidence_incomplete", out
    monkeypatch.setattr(reviews, "respond", real)
    pick(repo, conn, run_id, out, "retry")
    assert go(repo, run_id)["state"] == "done" and calls(conn, run_id, method="implement") == 2
