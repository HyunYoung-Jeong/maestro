"""Regressions for the P8 independent review (36 items; reproductions from the review, fake adapters
and stub CLIs only). Every test here fails on 98cd789."""

import importlib.util
import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from maestro import MaestroError, decisions, packets, questions, reporting, reviews, specialists, store
from maestro.adapters import Budget, FINDINGS_SCHEMA, FakeAdapter, antigravity
from maestro.cli import main
from maestro.model_registry import load_models

from test_adapters import CFG
from test_p8_specialists import (ADVICE, REAL_SUMMARY, brief_ref, claim, doc_out, edit_models, invocations, play,
                                 sha, submit, submit_err)
from test_questions import DELEGATE, answer, ask, classify_as, committed_decision
from test_review_loop import FINDING, V1, implement, respond, review, setup_run, state, wait_done
from test_sandbox import shim, stub  # noqa: F401  (fixtures)

TOKEN = "xoxb-" + "1234567890-FAKEFAKEFAKE"
OPTS = [{"label": "Keep the existing records"}, {"label": "Delete them"}]
REPO = Path(__file__).resolve().parents[1]


def flow_err(repo, *args):
    repo._capsys.readouterr()
    main([str(a) for a in args])
    return json.loads(repo._capsys.readouterr().out)["error"]


def config(repo, text):
    with open(repo.root / "orchestration" / "config.toml", "a") as f:
        f.write("\n" + text + "\n")


def brief_quote(section, quote, answer="per the brief", route="document"):
    return {"route": route, "answer": answer, "choice": "A",
            "refs": [{"kind": "brief", "version": 1, "section": section, "quote": quote}]}


def gate(repo, run_id, job_id):
    return repo.flow("specialists", run_id, "--gate", job_id)


def required_doc(repo, conn, run_id, **kw):
    ref, digest = brief_ref(repo, run_id)
    play(repo, academic_writer=doc_out([claim(ref, digest)]))
    return ref, digest, submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref],
                               required=True, **kw)


# --- 1. model output and verification ----------------------------------------------------------------

def test_q410_a_document_route_without_a_conclusion_goes_to_a_person(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {**brief_quote("constraints.0", "Preserve existing run records."), "choice": None})
    q = ask(repo, run_id, issue="empty answer", options=OPTS)
    assert (q["route"], q["state"]) == ("human", "open") and "no conclusion" in q["route_detail"]


def test_q218_a_conclusion_must_quote_its_cited_section(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, brief_quote("constraints.0", "Delete existing run records", "Delete existing run records"),
                brief_quote("run_id", run_id))
    contradicting, trivia = ask(repo, run_id, issue="records", options=OPTS), ask(repo, run_id, issue="ids", options=OPTS)
    assert (contradicting["route"], contradicting["state"]) == ("human", "open")
    assert "quote" in contradicting["route_detail"] and "quote" in trivia["route_detail"]
    classify_as(repo, brief_quote("constraints.0", "Preserve   existing run\nrecords", "keep them"))
    ok = ask(repo, run_id, issue="keep", options=OPTS)                     # verbatim (whitespace-normalised)
    assert (ok["route"], ok["state"]) == ("document", "answered")
    rec = json.loads((repo.root / ".maestro" / "runs" / run_id / "decisions" / f"{ok['question_id']}.json").read_text())
    assert rec["quotes"][0]["quote"] == "Preserve   existing run\nrecords" and rec["explanation"] == "keep them"
    assert rec["option"]["id"] == "A"


def test_q218_cited_refs_that_disagree_go_to_a_person(repo):
    run_id, conn = setup_run(repo, {})
    cls = brief_quote("constraints.0", "Preserve existing run records.")
    cls["refs"] = [dict(cls["refs"][0], conclusion="keep"), dict(cls["refs"][0], conclusion="delete")]
    classify_as(repo, cls)
    q = ask(repo, run_id, issue="conflict")
    assert q["route"] == "human" and "conflicting" in q["route_detail"]


def test_q397_classifier_options_cannot_carry_effects_or_aliases(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {"route": "human", "options": [
        {"id": "A", "label": "Keep current limit", "effect": {"extra_real_calls": 100}, "aliases": ["no"]}]})
    q = ask(repo, run_id, issue="limit", options=[{"id": "K", "label": "keep"}])
    assert q["route"] == "unclassified" and q["options"] == [{"id": "A", "label": "keep"}]
    out = answer(repo, run_id, q["question_id"], {"choice": "B"})
    assert out["outcome"] == "invalid"
    assert not conn.execute("SELECT 1 FROM events WHERE run_id=? AND type='run_decision_recorded'", (run_id,)).fetchone()


def test_q397_an_asker_cannot_attach_effects_either_and_budget_options_go_to_a_person(repo):
    run_id, conn = setup_run(repo, {})
    bad = flow_err(repo, "ask", run_id, "--file", repo.save("q.json", {
        "asker": "claude_lead", "issue": "x", "text": "x", "blocked_tasks": [{"task_id": "T-1"}],
        "options": [{"id": "A", "label": "ok", "effect": {"extra_real_calls": 100}}]}))
    assert bad["code"] == "invalid_question"
    classify_as(repo, {**DELEGATE, "options": [{"id": "A", "template": "extra_review_round"}]})
    q = ask(repo, run_id, issue="budget via delegate")
    assert q["route"] == "human" and "budget" in q["route_detail"]
    assert q["options"][0]["effect"] == {"extra_review_rounds": 1} and q["options"][0]["label"].startswith("이번 run만")


def draft_with(repo, text, s=REAL_SUMMARY):
    run_id, conn = setup_run(repo, {})
    config(repo, '[reporting]\ndrafter = "human_interface"')
    play(repo, human_interface={"output": {"text": text, "figures": {}}})
    return reporting.draft(repo.root, conn, run_id, s)


def test_s278_a_recorded_number_attributed_to_another_quantity_is_refused(repo):
    d = draft_with(repo, "16 validations so far")                       # 16 is `changes`, not validations
    assert d["used"] is False and "literal digit" in d["mismatches"][0]


@pytest.mark.parametrize("text", ["-16 changes", "1e9 changes", "1,000 changes", ".75 validations", "총999건"])
def test_s47_signed_formatted_scientific_and_glued_numbers_are_refused(repo, text):
    d = draft_with(repo, text)
    assert d["used"] is False


@pytest.mark.parametrize("text", ["Q-2 is open", "r-ffffffffffff is waiting"])
def test_s279_ids_match_exactly_and_hex_ids_are_checked(repo, text):
    s = {**REAL_SUMMARY, "decisions_needed": [{"question_id": "Q-20", "state": "open"}]}
    s["in_progress"] = {"waiting_tasks": []}
    d = draft_with(repo, text, s)
    assert d["used"] is False
    assert specialists.render_draft("{id:Q-2} is open", s)[1] == ["unknown id placeholder {id:Q-2}"]


def test_s294_a_claim_section_must_exist_in_the_cited_input(repo):
    run_id, conn = setup_run(repo, {})
    ref, digest = brief_ref(repo, run_id)
    play(repo, academic_writer=doc_out([claim(ref, digest, section="nonexistent")]))
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref])
    assert (out["state"], out["failure"]) == ("failed", "claims_invalid") and "nonexistent" in out["failure_detail"]


def test_s414_advice_option_ids_are_unique_and_the_recommendation_is_one_of_them(repo):
    run_id, conn = setup_run(repo, {"strategic_advisor": {"output": {
        "options": [{"id": "A", "summary": "x", "risks": []}, {"id": "A", "summary": "y", "risks": []}],
        "recommendation": "X", "claims": []}}})
    out = submit(repo, run_id, job_id="S-1", kind="advice", purpose="x")
    assert (out["state"], out["failure"]) == ("failed", "claims_invalid")
    assert "duplicate option id A" in out["failure_detail"] and "'X'" in out["failure_detail"]


def doc_cls(d):
    from test_questions import document
    return document(d)


@pytest.mark.parametrize("case", ["other_task", "other_run", "not_on_branch"])
def test_q243_a_cited_decision_must_belong_to_this_run_task_and_branch_history(repo, case):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn, scope="T-2" if case == "other_task" else "global")
    if case == "other_run":
        conn.execute("UPDATE decisions SET run_id='r-000000000000' WHERE decision_id=?", (d["decision_id"],))
        conn.commit()
    if case == "not_on_branch":
        conn.execute("UPDATE decisions SET commit_sha=? WHERE decision_id=?", ("1" * 40, d["decision_id"]))
        conn.commit()
    classify_as(repo, doc_cls(decisions.get(conn, d["decision_id"])))
    q = ask(repo, run_id, issue=case, options=OPTS)                      # a T-1 question
    assert (q["route"], q["state"]) == ("human", "open"), q["route_detail"]
    sent = invocations(conn, method="classify")[-1]["result"]["extra"]["packet"]["decisions.json"]
    assert d["decision_id"] not in sent                                  # never offered to the classifier


def test_q249_an_uncommitted_superseding_decision_does_not_void_a_committed_one(repo):
    run_id, conn = setup_run(repo, {})
    d = committed_decision(conn)
    did = decisions.new_decision_id()
    decisions.record(conn, "main", decisions.render(did, "global", "Newer rule for windows.", "r", "e",
                                                    supersedes=d["decision_id"]), decision_id=did)
    decisions.mark(conn, did, {"status": "decision_pending", "reason": "hook rejected"})
    conn.commit()
    classify_as(repo, doc_cls(d))
    q = ask(repo, run_id, issue="window", options=OPTS)
    assert (q["route"], q["state"]) == ("document", "answered"), q["route_detail"]


# --- 2. fallback and budget --------------------------------------------------------------------------

def fallback_run(repo, fallbacks, monkeypatch, attempts=2, scenario=None):
    edit_models(repo, lambda d: (d["roles"]["operations_assistant"].update(fallback=fallbacks),
                                 d["policy"].update(max_attempts_per_job=attempts)))
    monkeypatch.setattr(reviews, "preapproved_fallbacks", lambda root: ["operations_assistant"])
    return setup_run(repo, scenario if scenario is not None else {"operations_assistant": {"failure": "timeout"}})


def test_s142_an_approval_is_bound_to_the_concrete_model_it_resolved_to(repo):
    edit_models(repo, lambda d: d["roles"]["academic_writer"].update(
        effort="extra", fallback=[{"model_ref": "neon", "effort": "high"}]))
    run_id, conn = setup_run(repo, {})
    repo.flow("decide", run_id, "--file", repo.save("d.json", {
        "decision": "ok", "approve_fallbacks": [{"role": "academic_writer", "model_ref": "neon", "effort": "high"}]}))
    run = store.get_run(conn, run_id)
    routing = specialists._routing(conn, repo.root, run)
    fb = routing["roles"]["academic_writer"]["fallback"][0]
    assert specialists._approved(conn, routing, run_id, "academic_writer", fb)
    remapped = {**fb, "model_id": "another-model", "effort_map": {"high": {"model_id": "gemini-other"}}}
    assert specialists._approved(conn, routing, run_id, "academic_writer", remapped) is None
    assert specialists._approved(conn, routing, run_id, "academic_writer", {**fb, "adapter": "claude"}) is None
    err = flow_err(repo, "decide", run_id, "--file", repo.save("d2.json", {
        "decision": "x", "approve_fallbacks": [{"role": "academic_writer", "model_ref": "carbon", "effort": "low"}]}))
    assert err["code"] == "invalid_decision"


def test_s184_at_most_one_fallback_runs(repo, monkeypatch):
    fbs = [{"model_ref": "neon", "effort": "low", "approval": "preapproved_low_risk"},
           {"model_ref": "carbon", "effort": "low", "approval": "preapproved_low_risk"}]
    run_id, conn = fallback_run(repo, fbs, monkeypatch, attempts=3)
    out = submit(repo, run_id, job_id="S-1", kind="ops", purpose="ops")
    assert len(invocations(conn)) == 2 and out["attempts"][-1]["refused"] == "fallback_used"


def test_s184_an_unsupported_primary_still_allows_only_one_fallback(repo, monkeypatch):
    edit_models(repo, lambda d: d["registry"]["hydrogen"]["effort_map"].update(low="unsupported"))
    fbs = [{"model_ref": "neon", "effort": "low", "approval": "preapproved_low_risk"},
           {"model_ref": "carbon", "effort": "low", "approval": "preapproved_low_risk"}]
    run_id, conn = fallback_run(repo, fbs, monkeypatch)
    submit(repo, run_id, job_id="S-1", kind="ops", purpose="ops")
    assert len(invocations(conn)) == 1


@pytest.mark.parametrize("value", [0, "2", 4, True])
def test_s182_max_attempts_per_job_is_validated_at_load(repo, value):
    edit_models(repo, lambda d: d["policy"].update(max_attempts_per_job=value))
    with pytest.raises(MaestroError) as e:
        load_models(repo.root)
    assert e.value.code == "invalid_models"


@pytest.mark.parametrize("value", [True, "false", 1])
def test_allow_unverified_effort_may_only_be_false(repo, value):  # F-17: the key is read, not ignored
    edit_models(repo, lambda d: d["policy"].update(allow_unverified_effort=value))
    with pytest.raises(MaestroError) as e:
        load_models(repo.root)
    assert e.value.code == "invalid_models" and "allow_unverified_effort" in str(e.value)


class Killed(BaseException):
    pass


def test_s240_an_interrupted_fallback_keeps_its_model_and_approval(repo, monkeypatch):
    run_id, conn = fallback_run(repo, [{"model_ref": "neon", "effort": "low", "approval": "preapproved_low_risk"}],
                                monkeypatch, scenario={"operations_assistant#1": {"failure": "timeout"}})
    orig = FakeAdapter.structured

    def structured(self, packet_dir, schema, role_cfg, *a, **kw):
        if role_cfg["model_ref"] == "neon":
            raise Killed()
        return orig(self, packet_dir, schema, role_cfg, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    with pytest.raises(Killed):
        specialists.submit(repo.root, conn, run_id, {"job_id": "S-1", "kind": "ops", "purpose": "ops"})
    row = invocations(conn)[-1]
    assert row["ok"] is None and row["result"]["requested_model"] == "gemini-4-neon-low"
    assert row["result"]["extra"]["fallback"]["approval"].startswith("preapproved_low_risk")
    shown = repo.flow("specialists", run_id, "--job", "S-1")["calls"][-1]
    assert shown["fallback"]["to"] == "neon" and shown["requested_model"] == "gemini-4-neon-low"


def test_s228_an_invalid_timeout_reserves_no_invocation(repo):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    config(repo, "[specialists.timeout_seconds]\nadvice = 5")
    assert submit_err(repo, run_id, job_id="S-1", kind="advice", purpose="x")["code"] == "invalid_config"
    assert invocations(conn) == []


def test_s502_document_review_attempts_persist_across_gate_calls(repo):
    edit_models(repo, lambda d: d["policy"].update(max_attempts_per_job=1))
    run_id, conn = setup_run(repo, {"doc_review:claude_reviewer": {"failure": "timeout"}})
    required_doc(repo, conn, run_id)
    gate(repo, run_id, "S-1")
    gate(repo, run_id, "S-1")
    assert len([r for r in invocations(conn, method="doc_review") if r["role"] == "claude_reviewer"]) == 1


# --- 3. document gate --------------------------------------------------------------------------------

def test_s364_a_required_document_needs_both_reviewers(repo):
    run_id, conn = setup_run(repo, {})
    ref, _ = brief_ref(repo, run_id)
    one = submit_err(repo, run_id, job_id="S-1", kind="document", purpose="p", input_refs=[ref], required=True,
                     reviewers=["claude"])
    dup = submit_err(repo, run_id, job_id="S-1", kind="document", purpose="p", input_refs=[ref],
                     reviewers=["claude", "claude"])
    assert one["code"] == "invalid_job" and dup["code"] == "invalid_input"


def test_s509_reviews_from_the_same_adapter_are_not_independent(repo):
    edit_models(repo, lambda d: d["roles"]["codex_reviewer"].update(model_ref="opus"))   # both reviewers Claude
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    g = gate(repo, run_id, "S-1")["gate"]
    assert g["status"] == "pending" and g["missing"] == ["codex"]
    ev = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='document_review_discarded'",
                      (run_id,)).fetchone()
    assert "already ran on claude" in json.loads(ev[0])["reason"]


def test_s475_changed_claims_invalidate_the_reviews(repo):
    run_id, conn = setup_run(repo, {})
    ref, digest, _ = required_doc(repo, conn, run_id)
    assert gate(repo, run_id, "S-1")["gate"]["status"] == "passed"
    play(repo, academic_writer=doc_out([claim(ref, digest, cid="C-9")]))     # same text and evidence
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True,
                 rerun=True)
    assert out["gate"]["status"] == "pending"


def test_s434_a_rerun_never_drops_the_required_gate_or_changes_kind(repo):
    run_id, conn = setup_run(repo, {})
    ref, digest, _ = required_doc(repo, conn, run_id)
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], rerun=True)
    assert out["required"] is True
    assert [j["job_id"] for j in specialists.required_pending(repo.root, conn, store.get_run(conn, run_id))] == ["S-1"]
    err = submit_err(repo, run_id, job_id="S-1", kind="advice", purpose="x", rerun=True)
    assert err["code"] == "job_conflict"


def test_s402_completion_waits_for_a_required_document_being_written(repo, monkeypatch):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    ref, digest = brief_ref(repo, run_id)
    play(repo, academic_writer=doc_out([claim(ref, digest)]))
    seen, orig = [], FakeAdapter.structured

    def structured(self, packet_dir, schema, role_cfg, *a, **kw):
        if kw.get("method") == "document":                              # the last response lands meanwhile
            seen.append(respond(repo, run_id, r["jobs"][0], [])["state"])
        return orig(self, packet_dir, schema, role_cfg, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True)
    assert seen == ["responding"] and state(conn, run_id) == "responding"


def test_s497_reviews_are_never_credited_to_evidence_they_did_not_see(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    flag, orig_resolve, orig_status = [], specialists._resolve, specialists.gate_status

    def resolve(root, conn_, run, ref):
        name, text = orig_resolve(root, conn_, run, ref)
        return (name, text + "\n// candidate B") if flag and not flag.pop() else (name, text)

    def gate_status(*a, **kw):
        out = orig_status(*a, **kw)
        flag[:] = [False]                                              # the next read sees B, once
        return out
    monkeypatch.setattr(specialists, "_resolve", resolve)
    monkeypatch.setattr(specialists, "gate_status", gate_status)
    specialists.gate(repo.root, conn, run_id, "S-1")
    flag.clear()
    assert invocations(conn, method="doc_review") == []


def test_s475b_a_missing_or_modified_review_artifact_fails_the_gate(repo):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    assert gate(repo, run_id, "S-1")["gate"]["status"] == "passed"
    for f in (repo.root / ".maestro" / "runs" / run_id / "specialists" / "S-1" / "r1").glob("review-claude*.json"):
        f.unlink()
    st = repo.flow("specialists", run_id, "--job", "S-1")["gate"]   # a lost clean review is reviewed again
    assert st["status"] == "pending" and st["missing"] == ["claude"] and "missing or modified" in st["lost"][0]


def test_s489_a_cancelled_run_refuses_document_reviews(repo):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    repo.flow("cancel", run_id)
    assert flow_err(repo, "specialists", run_id, "--gate", "S-1")["code"] == "invalid_state"
    assert invocations(conn, method="doc_review") == []


# --- 4. input confidentiality and packet isolation ---------------------------------------------------

def test_q431_s163_a_token_after_an_escaped_newline_never_reaches_a_model(repo):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    ask(repo, run_id, issue="log", text=f"the log says:\n{TOKEN}")
    submit(repo, run_id, job_id="S-1", kind="advice", purpose=f"look at\n{TOKEN}")
    for inv in invocations(conn):
        assert TOKEN not in json.dumps(inv["result"]["extra"]["packet"]), inv["method"]


def test_s223_packets_stay_outside_the_project_whatever_tmpdir_says(repo, monkeypatch):
    inside = repo.root / "tmp"
    inside.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(inside))
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    out = submit(repo, run_id, job_id="S-1", kind="advice", purpose="x")
    assert not Path(out["calls"][0]["cwd"]).resolve().is_relative_to(repo.root.resolve())


def test_s161_instruction_names_and_collisions_fold_case_and_unicode(tmp_path):
    for name in ("inputs/task/T-1/src/agents.md", "inputs/task/T-1/Gemini.md", "inputs/CLAUDE.MD"):
        with pytest.raises(MaestroError) as e:
            specialists._write_inputs(tmp_path / name.replace("/", "_"), {name: "x"}, ())
        assert e.value.code == "invalid_input"
    with pytest.raises(MaestroError):
        specialists._write_inputs(tmp_path / "c", {"inputs/a/Read.md": "1", "inputs/a/read.md": "2"}, ())
    assert packets.path_problem("src/agents.md") == "instruction_file"


# --- 5. other ----------------------------------------------------------------------------------------

def test_s389_a_concurrent_submit_of_a_running_job_never_calls_again(repo, monkeypatch):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    inner, orig = [], FakeAdapter.structured

    def structured(self, *a, **kw):
        if not inner:
            inner.append(submit_err(repo, run_id, job_id="S-1", kind="advice", purpose="x"))
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    assert submit(repo, run_id, job_id="S-1", kind="advice", purpose="x")["state"] == "done"
    assert inner[0]["code"] == "job_busy" and len(invocations(conn)) == 1


def test_r127_a_drafting_error_still_sends_the_template_report(repo):
    config(repo, '[reporting]\ndrafter = "human_interface"')
    run_id = repo.flow("new", "--topic", "draft")["run_id"]                # no plan yet: no routing
    conn = store.connect(repo.root / ".maestro")
    created = datetime.fromisoformat(store.get_run(conn, run_id)["created_at"])
    rep = reporting.tick(repo.root, conn, run_id, now=created + timedelta(minutes=61))
    assert rep["draft"]["used"] is False and rep["draft"]["failure"].startswith("draft_error")
    assert conn.execute("SELECT COUNT(*) FROM slack_outbox WHERE run_id=?", (run_id,)).fetchone()[0] == 1


def test_q434_a_classifier_preparation_failure_leaves_the_question_unclassified_and_parked(repo):
    run_id, conn = setup_run(repo, {})
    config(repo, '[packets]\ncanaries = ["CANARY-Q-77"]')
    q = ask(repo, run_id, issue="canary", text="does CANARY-Q-77 matter?")
    assert q["route"] == "unclassified" and "secret_detected" in q["route_detail"]
    assert q["run_state"] == "needs_decision" and invocations(conn) == []


def test_probe28_the_probe_rejects_unknown_and_malformed_arguments():
    spec = importlib.util.spec_from_file_location("probe_p8", REPO / "scripts" / "step0" / "probe_p8.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert probe.parse_args(["--steps=c,d,h"]).steps == {"c", "d", "h"}
    assert probe.parse_args(["--dry-run"]).dry_run is True
    for bad in (["--dryrun"], ["--steps"], ["--steps", "x"], ["--step", "c"]):
        with pytest.raises(SystemExit):
            probe.parse_args(bad)


def test_q235_a_unicode_digit_index_is_rejected_not_a_crash(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, brief_quote("constraints.²", "Preserve existing run records."))
    q = ask(repo, run_id, issue="superscript")
    assert q["route"] == "human" and "not found" in q["route_detail"]


@pytest.mark.parametrize("doc", [{"kind": []}, {"kind": "document", "reviewers": [{}]}])
def test_s350_malformed_kind_or_reviewers_are_invalid_input(repo, doc):
    run_id, conn = setup_run(repo, {})
    ref, _ = brief_ref(repo, run_id)
    assert submit_err(repo, run_id, **{"job_id": "S-1", "purpose": "x", "input_refs": [ref], **doc})["code"] \
        == "invalid_input"


def test_a65_an_exit_zero_print_timeout_envelope_is_a_timeout(stub):  # noqa: F811
    stub.play(json.dumps({"status": "ERROR", "error": "partial"}), rc=0,
              stderr='AGY_ERROR: {"short_error":"print timeout","reason":"print_timeout"}\n')
    res = antigravity.review(stub.packet, FINDINGS_SCHEMA, CFG["agy"], Budget(30), prompt="P", out_dir=stub.out,
                             job_id="J-1")
    assert res.failure == "timeout"


def test_a_running_claim_left_by_a_killed_process_can_be_taken_over(repo):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    submit(repo, run_id, job_id="S-1", kind="advice", purpose="x")
    conn.execute("UPDATE specialist_jobs SET state='running', updated_at='2000-01-01T00:00:00+00:00'")
    conn.commit()
    out = submit(repo, run_id, job_id="S-1", kind="advice", purpose="x", rerun=True)
    assert (out["state"], out["revision"]) == ("done", 2)


def test_a_citation_written_as_ref_hash_section_matches_its_evidence():
    """Real Carbon output (2026-12-17) cites `run:brief-v1.json#constraints` with that ref and section
    as evidence; a citation naming neither its ref nor ref#section is still refused."""
    from maestro import specialists
    text = '{"constraints": ["x"], "goal": "g"}'
    digest = __import__("hashlib").sha256(text.encode()).hexdigest()
    ev = [{"ref": "run:brief-v1.json", "section": "constraints", "sha256": digest}]
    base = {"claim_id": "C-1", "evidence": ev, "kind": "fact", "location": "summary", "status": "verified"}
    inputs = {"run:brief-v1.json": (digest, text)}
    for good in ("run:brief-v1.json", "run:brief-v1.json#constraints"):
        probs = specialists.check_claims([{**base, "citation_ref": good}], inputs)
        assert not [p for p in probs if "citation" in p], probs
    probs = specialists.check_claims([{**base, "citation_ref": "run:brief-v1.json#goal"}], inputs)
    assert any("has no input source" in p for p in probs)
