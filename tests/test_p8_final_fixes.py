"""Regressions for the last Codex check of P8 (edge cases left partial, and its three new findings).
Fake adapters only; every test here fails on 898d352."""

import json
import time

import pytest

from maestro import integration, packets, questions, reviews, specialists, store
from maestro.adapters import FakeAdapter

from test_p7_parallel import delegation
from test_p7_review_fixes import resubmit
from test_p8_review_fixes import TOKEN, brief_quote, config, flow_err, required_doc
from test_p8_specialists import ADVICE, REAL_SUMMARY, claim, doc_out, edit_models, invocations, play, sha, submit_err
from test_p8_verify_fixes import TWO, code_review_waiting, gate_out, once, run_dir
from test_questions import ask, classify_as
from test_review_loop import FINDING, respond, setup_run, state


# --- drafts ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["⁹⁹ validations", "－{changes}", "‐{changes}", "Ⅻ runs", "½ done"])
def test_5_unicode_numbers_and_minus_signs_are_refused(text):
    assert specialists.render_draft(text, REAL_SUMMARY)[0] is None


def test_46_a_path_assembled_across_placeholders_is_refused():
    s = {**REAL_SUMMARY, "decisions_needed": [{"question_id": "Q-2"}]}
    rendered, problems = specialists.render_draft("see /{id:Q-2}/file.txt", s)
    assert rendered is None and any("rendered" in p for p in problems)


# --- markdown sections -------------------------------------------------------------------------------

def test_7_a_fence_closes_only_on_a_bare_fence_line():
    text = "# Real\n```\n```python\n# Ghost\n```\nafter\n"
    assert specialists.section_text(text, "Ghost") is None
    assert specialists.section_text("~~~~\n~~~\n# Ghost\n~~~~\n", "Ghost") is None    # shorter: still open


def test_49_a_multi_line_setext_title_is_one_heading():
    text = "Line one\nline two\n========\nbody\n"
    assert specialists.section_text(text, "Line one line two") == text.rstrip("\n")
    assert specialists.section_text(text, "line two") is None


def test_new477_heading_parsing_is_linear_in_the_line_length():
    t0 = time.monotonic()
    specialists.section_text("# a" + " " * 50000 + "b\nbody\n", "missing")
    assert time.monotonic() - t0 < 1
    assert specialists.section_text("# C#\nx\n", "C#") and specialists.section_text("# T ##\nx\n", "T")


# --- questions ---------------------------------------------------------------------------------------

def test_9_a_superseded_delegation_serves_no_task(repo):
    run_id, conn = setup_run(repo, {})
    integration.delegate(repo.root, conn, run_id, delegation("W-1", "T-1", []))
    resubmit(repo, run_id)                                          # W-1 was delegated under plan v1
    err = flow_err(repo, "ask", run_id, "--file", repo.save("q.json", {
        "asker": "claude_worker", "issue": "x", "text": "x", "task_id": "T-1",
        "blocked_tasks": [{"task_id": "W-1", "resume_point": "implementing"}]}))
    assert err["code"] == "invalid_question"


def test_9_an_unrecorded_worker_is_refused_in_a_single_task_plan(repo):
    run_id, conn = setup_run(repo, {})
    err = flow_err(repo, "ask", run_id, "--file", repo.save("q.json", {
        "asker": "claude_worker", "issue": "x", "text": "x", "task_id": "T-1",
        "blocked_tasks": [{"task_id": "W-7", "resume_point": "implementing"}]}))
    assert err["code"] == "invalid_question"


def test_31_a_missing_review_policy_while_parking_leaves_the_question_unclassified_and_parked(repo, monkeypatch):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, brief_quote("constraints.0", "Preserve existing run records."))
    plan = json.loads((run_dir(repo, run_id) / "plan-v1.json").read_text())
    policy = run_dir(repo, run_id) / plan["review_policy_ref"]
    orig, saved = FakeAdapter.structured, policy.read_bytes()

    def structured(self, *a, **kw):
        policy.unlink()                                             # vanishes mid-classification
        return orig(self, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    q = ask(repo, run_id, issue="records", options=TWO)
    policy.write_bytes(saved)
    assert (q["route"], q["state"]) == ("unclassified", "open") and q["run_state"] == "needs_decision"


def test_new539_the_recommendation_follows_the_runtime_renumbering(repo):
    run_id, conn = setup_run(repo, {})
    classify_as(repo, {"route": "human", "options": [{"id": "A", "template": "hold"}], "recommendation": "A"})
    q = ask(repo, run_id, issue="rounds", options=[{"template": "extra_review_round"}])
    assert [o.get("template") for o in q["options"]] == ["extra_review_round", "hold"]
    assert q["classification"]["recommendation"] == "B"
    classify_as(repo, {"route": "human", "options": [], "recommendation": "Z"})
    assert ask(repo, run_id, issue="other", options=TWO)["classification"]["recommendation"] is None


# --- config, secrets, approvals ----------------------------------------------------------------------

@pytest.mark.parametrize("value", ["nan", "inf", "+inf"])
def test_15_a_non_finite_inherited_timeout_is_refused(repo, value):
    run_id, conn = setup_run(repo, {})
    with open(repo.root / "orchestration" / "config.toml", "a") as f:
        f.write(f"timeout_seconds = {value}\n")                   # still inside [review]
    assert submit_err(repo, run_id, job_id="S-1", kind="ops", purpose="x")["code"] == "invalid_config"
    assert invocations(conn) == []


def test_25_an_escape_inside_a_token_cannot_hide_it():
    assert packets.has_secret('{"log": "\\u0078' + TOKEN[1:] + '"}')
    assert packets.has_secret('{"log": "' + TOKEN[:6] + '\\u0031' + TOKEN[7:] + '"}')


def test_44_a_missing_fallback_skips_only_its_own_approval(repo):
    edit_models(repo, lambda d: d["roles"]["academic_writer"].update(
        effort="extra", fallback=[{"model_ref": "neon", "effort": "high"}, {"model_ref": "carbon", "effort": "low"}]))
    run_id, conn = setup_run(repo, {})
    approval = {"decision": "ok", "approve_fallbacks": [
        {"role": "academic_writer", "model_ref": "neon", "effort": "high"},
        {"role": "academic_writer", "model_ref": "carbon", "effort": "low"}]}
    repo.flow("decide", run_id, "--file", repo.save("d.json", approval))
    edit_models(repo, lambda d: (d["registry"]["neon"]["effort_map"].update(high={"model_id": "gemini-4-neon-other"}),
                                 d["roles"]["academic_writer"].update(fallback=[{"model_ref": "neon", "effort": "high"}])))
    resubmit(repo, run_id)                                          # neon remapped, carbon gone
    repo.flow("decide", run_id, "--file", repo.save("d.json", approval))
    routing = specialists._routing(conn, repo.root, store.get_run(conn, run_id))
    assert specialists._approved(conn, routing, run_id, "academic_writer", routing["roles"]["academic_writer"]["fallback"][0])
    ev = [json.loads(p) for (p,) in conn.execute("SELECT payload FROM events WHERE type='run_decision_recorded'")][-1]
    assert ev["skipped"][0]["model_ref"] == "carbon"


# --- jobs and the gate -------------------------------------------------------------------------------

def test_29_45_the_call_runs_with_the_timeout_frozen_at_claim(repo, monkeypatch):
    run_id, conn = setup_run(repo, {"strategic_advisor": ADVICE})
    config(repo, "[specialists.timeout_seconds]\nadvice = 10")
    orig_inputs, orig, seen = specialists._inputs, FakeAdapter.structured, []

    def inputs(*a, **kw):                                           # after the claim, before the call
        path = repo.root / "orchestration" / "config.toml"
        path.write_text(path.read_text().replace("advice = 10", "advice = 900"))
        return orig_inputs(*a, **kw)

    def structured(self, packet_dir, schema, role_cfg, budget, *a, **kw):
        seen.append(budget.timeout_s)
        return orig(self, packet_dir, schema, role_cfg, budget, *a, **kw)
    monkeypatch.setattr(specialists, "_inputs", inputs)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    specialists.submit(repo.root, conn, run_id, {"job_id": "S-1", "kind": "advice", "purpose": "x"})
    assert seen == [10]


def test_43_a_failure_before_any_call_leaves_no_blocker(repo):
    run_id, conn = setup_run(repo, {})
    text = '{"goal": "later evidence"}'
    play(repo, academic_writer=doc_out([claim("run:later.json", sha(text))]))
    job = dict(job_id="S-1", kind="document", purpose="paper", input_refs=["run:later.json"], required=True)
    assert submit_err(repo, run_id, **job)["code"] == "artifact_missing"
    assert specialists.required_pending(repo.root, conn, store.get_run(conn, run_id)) == []
    assert repo.flow("specialists", run_id)["jobs"] == []


def test_37_a_blocking_review_landing_after_done_fails_the_gate(repo, monkeypatch):
    run_id, conn, r, ref = code_review_waiting(repo)
    play(repo, **{"doc_review:claude_reviewer#1": {"findings": [FINDING]}})
    from test_p8_specialists import submit
    submit(repo, run_id, job_id="S-1", kind="document", purpose="paper", input_refs=[ref], required=True)
    respond(repo, run_id, r["jobs"][0], [])
    orig = FakeAdapter.structured
    inner = once(lambda: specialists.gate(repo.root, conn, run_id, "S-1"))

    def structured(self, packet_dir, schema, role_cfg, *a, **kw):
        if kw.get("method") == "doc_review" and role_cfg["role"] == "claude_reviewer":
            inner()                                                 # a second gate passes and completes first
        return orig(self, packet_dir, schema, role_cfg, *a, **kw)
    monkeypatch.setattr(FakeAdapter, "structured", structured)
    specialists.gate(repo.root, conn, run_id, "S-1")
    assert state(conn, run_id) == "done"
    assert repo.flow("specialists", run_id, "--job", "S-1")["gate"]["status"] == "failed"


def test_new915_a_superseded_review_never_blocks_independence(repo):
    run_id, conn = setup_run(repo, {})
    required_doc(repo, conn, run_id)
    run, row = store.get_run(conn, run_id), specialists._job(conn, run_id, "S-1")
    key = specialists._gate_key(repo.root, conn, run, row)[0]
    with store.tx(conn):                                            # an old claude review that ran on codex,
        for n, (adapter, ts) in enumerate((("codex", "2000-01-01T00:00:00+00:00"),  # then a newer one on claude
                                           ("claude", "2000-01-02T00:00:00+00:00"))):
            rel = f"specialists/S-1/r1/review-claude-A-old{n}.json"
            store.freeze(conn, run_id, run_dir(repo, run_id), rel,
                         json.dumps({**key, "adapter": adapter, "attempt_id": f"A-old{n}", "findings": []}).encode())
            conn.execute("INSERT INTO document_reviews VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, "S-1", 1, key["doc_sha256"], key["claims_sha256"], key["inputs_sha256"], "claude",
                          adapter, 0, rel, f"A-old{n}", ts))
    assert gate_out(repo, run_id)["gate"]["status"] == "passed"
