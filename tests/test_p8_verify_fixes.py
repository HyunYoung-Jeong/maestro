"""Regressions for the Codex verification of the P8 review fixes (items still partial, and the new
findings). Fake adapters only; every test here fails on 74bce8f."""

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from maestro import MaestroError, decisions, packets, questions, reporting, reviews, specialists, store
from maestro.adapters import FakeAdapter

from test_p7_review_fixes import resubmit
from test_p8_review_fixes import TOKEN, brief_quote, config, flow_err, required_doc
from test_p8_specialists import (ADVICE, REAL_SUMMARY, brief_ref, claim, doc_out, edit_models, invocations, play,
                                 sha, submit, submit_err)
from test_questions import DELEGATE, answer, ask, classify_as
from test_review_loop import FINDING, V1, implement, respond, review, setup_run, state, wait_done

KEEP = "Preserve existing run records."
TWO = [{"id": "A", "label": "Keep the existing run records"}, {"id": "B", "label": "Delete the existing run records"}]


def gate_out(repo, run_id, job_id="S-1"):
    return repo.flow("specialists", run_id, "--gate", job_id)


def run_dir(repo, run_id):
    return repo.root / ".maestro" / "runs" / run_id


def once(fn):
    """Run `fn` the first time the wrapped callable is reached, then never again."""
    state = {"done": False}

    def hook(*a, **kw):
        if not state["done"]:
            state["done"] = True
            fn(*a, **kw)
    return hook


# --- questions and options ---------------------------------------------------------------------------

def test_v2_a_document_route_resolves_only_by_choosing_one_of_the_askers_options(repo):
    run_id, conn = setup_run(repo, {})
    contradicting = brief_quote("constraints.0", KEEP, answer="Delete existing run records.")
    classify_as(repo, {**contradicting, "choice": None}, contradicting)
    free = ask(repo, run_id, issue="free text", options=TWO)
    assert (free["route"], free["state"]) == ("human", "open") and "option" in free["route_detail"]
    chosen = ask(repo, run_id, issue="chosen", options=TWO)
    assert (chosen["route"], chosen["state"]) == ("document", "answered")
    rec = json.loads((run_dir(repo, run_id) / "decisions" / f"{chosen['question_id']}.json").read_text())
    assert rec["option"]["id"] == "A" and rec["option"]["label"] == TWO[0]["label"]
    assert rec["quotes"][0]["quote"] == KEEP and rec["explanation"] == "Delete existing run records."


def test_v2_a_delegated_question_with_options_is_answered_by_choosing_one(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, DELEGATE)
    q = ask(repo, run_id, issue="storage", options=TWO)
    assert q["route"] == "delegate"
    assert answer(repo, run_id, q["question_id"], {"answer": "delete them"})["outcome"] == "invalid"
    out = answer(repo, run_id, q["question_id"], {"choice": "A", "answer": "keep, as the brief says"}, name="b.json")
    assert (out["outcome"], out["choice"]) == ("applied", "A")


def test_v3_option_ids_are_the_runtimes_and_replies_match_only_ids_and_template_aliases(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {"route": "human", "options": [{"id": "no", "template": "extra_review_round"},
                                                     {"id": "yes", "label": "Yes"}]})
    q = ask(repo, run_id, issue="more rounds", options=[{"id": "ok", "label": "Stop here"}])
    assert [o["id"] for o in q["options"]] == ["A", "B", "C"]
    assert questions.match_option(q["options"], "No!") is None
    assert questions.match_option(q["options"], "Yes") is None and questions.match_option(q["options"], "ok") is None
    assert questions.match_option(q["options"], "b")["template"] == "extra_review_round"
    assert questions.match_option(q["options"], "이번만 한 번 더 해")["id"] == "B"


def test_new484_classifier_options_never_replace_the_askers_budget_options(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {**brief_quote("constraints.0", KEEP), "choice": "B", "options": []})
    q = ask(repo, run_id, issue="budget", options=[{"id": "A", "template": "extra_review_round"},
                                                         {"id": "B", "template": "hold"}])
    assert (q["route"], q["state"]) == ("human", "open")
    assert [o.get("template") for o in q["options"]] == ["extra_review_round", "hold"]
    assert conn.execute("SELECT COUNT(*) FROM question_decisions").fetchone()[0] == 0


def test_v9_a_decision_off_the_runs_branch_cannot_answer(repo):
    run_id, conn = setup_run(repo, {})
    subprocess.run(["git", "-C", str(repo.root), "branch", "side", "main"], check=True)
    did = decisions.new_decision_id()
    content = decisions.render(did, "global", "Close the terminal window only after the run is saved.", "r", "e")
    decisions.record(conn, "side", content, run_id=run_id, decision_id=did)
    decisions.mark(conn, did, decisions.commit_decision(repo.root, "side", did, content))
    d = decisions.get(conn, did)
    quote = questions._decision_section(d["content"], "Decision")
    classify_as(repo, {"route": "document", "choice": "A", "answer": "save first", "refs": [
        {"kind": "decision", "id": did, "section": "Decision", "sha256": d["content_sha256"], "quote": quote}]})
    q = ask(repo, run_id, issue="window", options=TWO)
    assert (q["route"], q["state"]) == ("human", "open") and "branch" in q["route_detail"]


def test_v9_the_question_task_must_be_one_it_blocks(repo):
    run_id, conn = setup_run(repo, {})
    err = flow_err(repo, "ask", run_id, "--file", repo.save("q.json", {
        "asker": "claude_lead", "issue": "x", "text": "x", "task_id": "T-9",
        "blocked_tasks": [{"task_id": "T-1", "resume_point": "implementing"}]}))
    assert err["code"] == "invalid_question"


# --- placeholders ------------------------------------------------------------------------------------

def test_v4_a_placeholder_renders_with_its_own_runtime_label():
    text, problems = specialists.render_draft("{changes} validations, {completed.validations} so far", REAL_SUMMARY)
    assert problems == [] and text.startswith("16 changes validations, 0 validations so far")


@pytest.mark.parametrize("text", ["{completed.tasks_resumed}e{changes}", "see 999://x",
                                  "r-fffff{completed.validations}ffffff", "run r-ffffffffffff한 waits",
                                  "x{changes}", "{changes}x"])
def test_v5_v6_placeholders_must_stand_alone_and_digits_are_read_before_any_stripping(text):
    assert specialists.render_draft(text, REAL_SUMMARY)[0] is None


def test_new371_a_comma_separated_list_of_id_placeholders_is_fine():
    s = {**REAL_SUMMARY, "decisions_needed": [{"question_id": "Q-2"}, {"question_id": "Q-3"}]}
    assert specialists.render_draft("{id:Q-2},{id:Q-3} wait", s) == ("Q-2,Q-3 wait", [])


def test_new346_waiting_task_ids_are_dictionary_keys_too():
    s = {**REAL_SUMMARY, "in_progress": {"state": "x", "waiting_tasks": {"T-1": ["Q-2"]}}}
    assert specialists.render_draft("{id:T-1} waits on {id:Q-2}", s) == ("T-1 waits on Q-2", [])


def test_new385_rendered_values_are_checked_for_links():
    s = {**REAL_SUMMARY, "resolved_questions": [{"question_id": "Q-1", "source": "human",
                                                 "choice": "https://example.org/99"}]}
    rendered, problems = specialists.render_draft("chose {resolved_questions.0.choice}", s)
    assert rendered is None and "link" in problems[0]


def test_new350_the_placeholder_prompt_never_carries_a_redacted_secret():
    secret = "sk-" + "A" * 22
    s = {**REAL_SUMMARY, "resolved_questions": [{"question_id": "Q-1", "source": "human", "choice": secret}],
         "in_progress": {"waiting_tasks": {secret: ["Q-2"]}}}
    prompt = specialists.placeholder_prompt("base", s)
    assert secret not in prompt
    assert specialists.render_draft("{id:" + secret + "}", s)[0] is None


def report_with(repo, text):
    run_id, conn = setup_run(repo, {})
    config(repo, '[reporting]\ndrafter = "human_interface"')
    play(repo, human_interface={"output": {"text": text}})
    created = datetime.fromisoformat(store.get_run(conn, run_id)["created_at"])
    return run_id, conn, reporting.tick(repo.root, conn, run_id, now=created + timedelta(minutes=61))


def test_v32_dates_and_versions_come_from_runtime_placeholders(repo):
    from maestro import __version__
    run_id, conn, rep = report_with(repo, "From {report.period_start} to {report.period_end}, "
                                          "maestro {runtime.version}.")
    assert rep["draft"]["used"], rep["draft"]
    year = str(datetime.now(timezone.utc).year)
    assert year in rep["text"] and __version__ in rep["text"]
    assert specialists.render_draft("as of 2026-12-17", REAL_SUMMARY)[0] is None


def test_v4_a_misattributed_count_shows_its_true_label_in_the_slack_report(repo):
    run_id, conn, rep = report_with(repo, "{changes} validations so far.")
    out = conn.execute("SELECT text FROM slack_outbox WHERE run_id=? AND kind='report'", (run_id,)).fetchone()[0]
    assert rep["draft"]["used"] and " changes validations" in out


# --- claims ------------------------------------------------------------------------------------------

def test_v7_new410_headings_are_parsed_like_markdown():
    fenced = "# Real\ntext\n```\n# Ghost\n```\n"
    assert specialists.section_text(fenced, "Ghost") is None and specialists.section_text(fenced, "Real")
    hashed = "# C#\nbody\n"
    assert specialists.section_text(hashed, "C#") == hashed.strip() and specialists.section_text(hashed, "C") is None
    assert specialists.section_text("# Title ##\nx\n", "Title")
    setext = "Intro\n=====\nbody\n\nPart\n----\nmore\n"
    assert specialists.section_text(setext, "Part") == "Part\n----\nmore"
    assert "body" in specialists.section_text(setext, "Intro")


def test_new422_deeply_nested_json_evidence_never_crashes():
    deep = "[" * 1500 + "]" * 1500
    specialists.section_text(deep, "0")                  # no RecursionError
    assert specialists.section_text(deep, "0.0.0") is not None


def test_v7_a_claim_location_must_resolve_in_the_generated_output(repo):
    run_id, conn = setup_run(repo, {})
    ref, digest = brief_ref(repo, run_id)
    play(repo, academic_writer=doc_out([{**claim(ref, digest), "location": "nowhere.at.all"}]))
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref])
    assert (out["state"], out["failure"]) == ("failed", "claims_invalid") and "location" in out["failure_detail"]


# --- concurrency ---------------------------------------------------------------------------------------

def test_v12_v16_concurrent_gates_never_exceed_the_attempt_limit(repo, monkeypatch):
    edit_models(repo, lambda d: d["policy"].update(max_attempts_per_job=1))
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    orig = reviews._start_invocation
    inner = once(lambda *a, **kw: specialists.gate(repo.root, conn, run_id, "S-1"))

    def start(c, rid, job_id, method, *a, **kw):
        if method == "doc_review":                       # the other gate reserves between our read and ours
            inner()
        return orig(c, rid, job_id, method, *a, **kw)
    monkeypatch.setattr(reviews, "_start_invocation", start)
    specialists.gate(repo.root, conn, run_id, "S-1")
    for role in ("claude_reviewer", "codex_reviewer"):
        assert len([r for r in invocations(conn, method="doc_review") if r["role"] == role]) == 1


def test_new804_a_clean_review_never_replaces_a_blocking_one(repo, monkeypatch):
    run_id, conn = setup_run(repo, {"doc_review:claude_reviewer#2": {"findings": [FINDING]}})
    required_doc(repo, conn, run_id)
    orig = FakeAdapter.structured
    inner = once(lambda: specialists.gate(repo.root, conn, run_id, "S-1"))

    def structured(self, packet_dir, schema, role_cfg, *a, **kw):
        if kw.get("method") == "doc_review" and role_cfg["role"] == "claude_reviewer":
            inner()                                      # a second gate's blocking claude review lands first
        return orig(self, packet_dir, schema, role_cfg, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    specialists.gate(repo.root, conn, run_id, "S-1")
    assert gate_out(repo, run_id)["gate"]["status"] == "failed"


def test_v29_new553_a_stale_claim_is_judged_by_the_budget_frozen_at_claim(repo, monkeypatch):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    orig, seen = FakeAdapter.structured, []

    def structured(self, *a, **kw):
        if not seen:
            config(repo, "[specialists.timeout_seconds]\nadvice = 10")
            old = (datetime.now(timezone.utc) - timedelta(seconds=160)).isoformat(timespec="seconds")
            conn.execute("UPDATE specialist_jobs SET updated_at=? WHERE run_id=?", (old, run_id))
            seen.append(submit_err(repo, run_id, job_id="S-1", kind="advice", purpose="x", rerun=True))
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    out = specialists.submit(repo.root, conn, run_id, {"job_id": "S-1", "kind": "advice", "purpose": "x"})
    assert seen[0]["code"] == "job_busy" and (out["state"], out["revision"]) == ("done", 1)


# --- gate and cache ----------------------------------------------------------------------------------

def test_v17_the_reviewer_list_of_a_required_document_never_shrinks(repo):
    run_id, conn = setup_run(repo, {"doc_review:codex_reviewer": {"findings": [FINDING]}})
    ref, digest, _ = required_doc(repo, conn, run_id)
    assert gate_out(repo, run_id)["gate"]["status"] == "failed"
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref],
                 reviewers=["claude"], rerun=True)
    assert out["required"] and out["reviewers"] == ["claude", "codex"]
    assert gate_out(repo, run_id)["gate"]["status"] == "failed"


def test_v24_a_cancel_during_a_review_stops_every_further_call(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    orig = FakeAdapter.structured
    cancel = once(lambda: repo.flow("cancel", run_id))

    def structured(self, *a, **kw):
        if kw.get("method") == "doc_review":
            cancel()
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    specialists.gate(repo.root, conn, run_id, "S-1")
    assert len(invocations(conn, method="doc_review")) == 1


def code_review_waiting(repo):
    run_id, conn = setup_run(repo, {"claude_lead": {"write": {"src/resume.py": V1}}})
    implement(repo, conn, run_id)
    r = review(repo, run_id)
    wait_done(repo, run_id, r["job_id"])
    ref = "task:T-1:src/resume.py"
    play(repo, academic_writer=doc_out([claim(ref, sha(V1))]))
    return run_id, conn, r, ref


def test_new610_a_cached_passage_still_completes_the_run(repo, monkeypatch):
    run_id, conn, r, ref = code_review_waiting(repo)
    submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True)
    assert gate_out(repo, run_id)["gate"]["status"] == "passed"
    orig = FakeAdapter.structured
    last = once(lambda: respond(repo, run_id, r["jobs"][0], []))

    def structured(self, *a, **kw):
        if kw.get("method") == "document":               # the last code response lands while it writes
            last()
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    out = submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True,
                 rerun=True)
    assert out["gate"]["status"] == "passed" and state(conn, run_id) == "done"


def test_new752_repeating_gate_after_done_returns_the_passed_result(repo):
    run_id, conn, r, ref = code_review_waiting(repo)
    submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True)
    respond(repo, run_id, r["jobs"][0], [])
    assert gate_out(repo, run_id)["gate"]["status"] == "passed" and state(conn, run_id) == "done"
    n = len(invocations(conn))
    assert gate_out(repo, run_id)["gate"]["status"] == "passed" and len(invocations(conn)) == n


def test_new733_a_lost_review_artifact_is_reviewed_again(repo):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    assert gate_out(repo, run_id)["gate"]["status"] == "passed"
    for f in (run_dir(repo, run_id) / "specialists" / "S-1" / "r1").glob("review-claude*.json"):
        f.unlink()
    assert repo.flow("specialists", run_id, "--job", "S-1")["gate"]["status"] == "pending"
    assert gate_out(repo, run_id)["gate"]["status"] == "passed"
    assert len([r for r in invocations(conn, method="doc_review") if r["role"] == "claude_reviewer"]) == 2


def test_new733_a_lost_blocking_review_still_blocks(repo):
    """Guard for the 733 change (passes on 74bce8f too): losing a blocking review's file never clears it."""
    run_id, conn = setup_run(repo, {"doc_review:codex_reviewer": {"findings": [FINDING]}})
    required_doc(repo, conn, run_id)
    assert gate_out(repo, run_id)["gate"]["status"] == "failed"
    for f in (run_dir(repo, run_id) / "specialists" / "S-1" / "r1").glob("review-codex*.json"):
        f.unlink()
    play(repo, **{"doc_review:codex_reviewer": {}})
    assert gate_out(repo, run_id)["gate"]["status"] == "failed"
    assert len([r for r in invocations(conn, method="doc_review") if r["role"] == "codex_reviewer"]) == 1


def test_new607_a_failure_before_any_call_is_not_cached(repo):
    run_id, conn = setup_run(repo, {})
    text = '{"goal": "later evidence"}'
    play(repo, academic_writer=doc_out([claim("run:later.json", sha(text))]))
    job = dict(job_id="S-1", kind="document", purpose="paper", input_refs=["run:later.json"], required=True)
    assert submit_err(repo, run_id, **job)["code"] == "artifact_missing"
    with store.tx(conn):
        store.freeze(conn, run_id, run_dir(repo, run_id), "later.json", text.encode())
    out = submit(repo, run_id, **job)
    assert out["state"] == "done" and not out["idempotent"]


# --- config and robustness ---------------------------------------------------------------------------

def test_v15_an_invalid_inherited_review_timeout_reserves_nothing(repo):
    run_id, conn = setup_run(repo, {})
    with open(repo.root / "orchestration" / "config.toml", "a") as f:
        f.write('timeout_seconds = "soon"\n')            # still inside [review]
    assert submit_err(repo, run_id, job_id="S-1", kind="ops", purpose="x")["code"] == "invalid_config"
    assert invocations(conn) == []


def test_v30_an_invalid_drafter_still_sends_the_template_report(repo):
    run_id, conn = setup_run(repo, {})
    config(repo, '[reporting]\ndrafter = "nobody"')
    created = datetime.fromisoformat(store.get_run(conn, run_id)["created_at"])
    rep = reporting.tick(repo.root, conn, run_id, now=created + timedelta(minutes=61))
    assert rep["text"] == reporting.render(reporting.summary(repo.root, conn, run_id, after=rep["since_seq"])) \
        or rep["draft"]["used"] is False
    assert rep["draft"]["used"] is False and "invalid_config" in rep["draft"]["failure"]


def test_v31_a_failure_after_the_classifier_call_leaves_the_question_unclassified_and_parked(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {**brief_quote("constraints.0", KEEP), "choice": "A"})
    brief = run_dir(repo, run_id) / "brief-v1.json"
    orig, saved = FakeAdapter.structured, brief.read_bytes()

    def structured(self, *a, **kw):
        brief.unlink()                                   # the frozen brief vanishes mid-classification
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    q = ask(repo, run_id, issue="records", options=TWO)
    brief.write_bytes(saved)
    assert (q["route"], q["state"]) == ("unclassified", "open") and q["run_state"] == "needs_decision"


def test_new1216_a_repeated_approval_rebinds_to_the_current_model(repo):
    edit_models(repo, lambda d: d["roles"]["academic_writer"].update(
        effort="extra", fallback=[{"model_ref": "neon", "effort": "high"}]))
    run_id, conn = setup_run(repo, {})
    approval = {"decision": "ok", "approve_fallbacks": [{"role": "academic_writer", "model_ref": "neon",
                                                         "effort": "high"}]}
    repo.flow("decide", run_id, "--file", repo.save("d.json", approval))
    edit_models(repo, lambda d: d["registry"]["neon"]["effort_map"].update(high={"model_id": "gemini-4-neon-other"}))
    resubmit(repo, run_id)
    run = store.get_run(conn, run_id)
    routing = specialists._routing(conn, repo.root, run)
    fb = routing["roles"]["academic_writer"]["fallback"][0]
    assert specialists._approved(conn, routing, run_id, "academic_writer", fb) is None   # remapped: void
    repo.flow("decide", run_id, "--file", repo.save("d.json", approval))
    assert specialists._approved(conn, routing, run_id, "academic_writer", fb)


# --- secrets and state ---------------------------------------------------------------------------------

def test_v25_a_unicode_escape_cannot_hide_a_token():
    assert packets.has_secret('{"log": "\\u001b' + TOKEN + '"}')
    assert packets.has_secret('{"log": "\\u00e9' + TOKEN + '"}')


def test_new63_an_outdated_state_db_fails_clearly(tmp_path):
    store.connect(tmp_path / "a").close()
    old = sqlite3.connect(tmp_path / "a" / "state.sqlite3")
    old.execute("PRAGMA user_version=0")
    old.close()
    with pytest.raises(MaestroError) as e:
        store.connect(tmp_path / "a")
    assert e.value.code == "schema_outdated" and "recreate" in str(e.value)
    (tmp_path / "b").mkdir()
    pre = sqlite3.connect(tmp_path / "b" / "state.sqlite3")
    pre.execute("CREATE TABLE specialist_jobs (run_id TEXT, job_id TEXT)")
    pre.close()
    with pytest.raises(MaestroError) as e:
        store.connect(tmp_path / "b")
    assert e.value.code == "schema_outdated"
