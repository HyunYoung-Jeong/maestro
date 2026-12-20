"""v0.4.5 review acceptance R01, R08, R12 (P0-1): what the lead actually receives at the model boundary
(the fake adapter records each prompt it gets) and what the packet it may read holds."""

import json

from acceptance import ask, answer, calls, drive, file_at, prompts, single, state
from test_review_loop import V1, V2

POLICY = """schema_version: 1
provider: file
grant_ttl_seconds: 120
scopes:
  default: [project]
  claude_lead: [project, research]
  codex_lead: [project, research]
destinations:
  file: [claude, codex]
  fake: [claude, codex]
seed:
  scope: [project]
  scope_by_kind: {knowledge: [research]}
"""
MEMORY = "MEM-ALPHA-7Q"
RELAYED = "RELAYED-BETA-3K"
DECIDED = "DECIDED-GAMMA-9Z"


def test_r01_memory_relayed_answer_and_runtime_decision_reach_the_lead_and_change_its_output(repo):
    v3 = "def resume():\n    return 'continue'  # gamma\n"
    run_id, conn = single(
        repo, {"claude_lead#1": {"write": {"src/resume.py": V1},
                                 "if_prompt": [{"contains": [MEMORY, RELAYED, DECIDED], "write": {"src/resume.py": v3}}]}},
        docs={"orchestration/memory-policy.yaml": POLICY,
              "docs/memory/knowledge/resume-support.md": f"# Resume support\n\nresume support keeps the job: {MEMORY}\n"},
        brief_changes={"clarifications": [{"id": "Q-1", "question": "Rerun tests on resume?",
                                           "answer": f"Only if the code changed. {RELAYED}", "source": "user_relayed"}]})
    q = ask(repo, conn, run_id, "Which return value marks a resumed review?")
    assert state(conn, run_id) == "needs_decision"
    res = answer(repo, conn, run_id, q["question_id"], {"answer": f"Return continue. {DECIDED}"})
    assert res["outcome"] == "applied" and state(conn, run_id) == "specified"
    out = drive(repo, run_id)
    assert out["state"] == "done", out
    [prompt] = prompts(repo, run_id)
    assert MEMORY in prompt and RELAYED in prompt and DECIDED in prompt
    assert "[user_relayed]" in prompt and "[human:terminal]" in prompt
    assert file_at(repo, run_id, "T-1", "src/resume.py") == v3  # the applied answer changed the output
    assert calls(conn, run_id, "claude_lead") == 1


def test_r01_control_without_the_decision_gives_the_default_output(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1},
                                                   "if_prompt": [{"contains": [DECIDED], "write": {"src/resume.py": V2}}]}})
    assert drive(repo, run_id)["state"] == "done"
    assert DECIDED not in prompts(repo, run_id)[0] and file_at(repo, run_id, "T-1", "src/resume.py") == V1


def test_r08_verbatim_answer_reaches_the_first_lead_input_with_its_hash_and_survives_a_restart(repo):
    phrase = "VERBATIM-DELTA-5R: keep the review job"

    def attach(run_id):
        repo.flow("attach-answer", run_id, "--question", "Q-1", "--file", "-", stdin=phrase.encode())
    from maestro.artifacts import sha256
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}},
                                 "codex_reviewer#1": {"findings": [{
                                     "id": "F-01", "criterion": "AC-1", "severity": "blocking", "location": "src/resume.py",
                                     "condition": "c", "expected": "continue", "observed": "restart", "evidence": "e",
                                     "verify": "v"}]},
                                 "claude_lead#2": {"write": {"src/resume.py": V2}}},
                          before_submit=attach,
                          brief_changes={"clarifications": [{"id": "Q-1", "question": "Rerun on resume?", "answer": phrase,
                                                             "source": "user_verbatim",
                                                             "answer_ref": {"path": "answers/Q-1.md",
                                                                            "sha256": sha256(phrase.encode())}}]})
    assert drive(repo, run_id)["state"] == "done"
    first, second = prompts(repo, run_id)  # the first call, then the fix call of a restarted lead packet
    for p in (first, second):
        assert phrase in p and "answers/Q-1.md (user_verbatim" in p
    packets = [json.loads(p.read_text()) for p in (repo.root / ".maestro" / "runs" / run_id / "packets").glob("*.json")]
    items = [i for pk in packets if pk["role"] == "claude_lead" for i in pk["items"] if i["path"] == "answers/Q-1.md"]
    assert items and {i["sha256"] for i in items} == {sha256(phrase.encode())}
    assert {i["provenance"] for i in items} == {"user"}


def test_r12_only_handoffs_of_the_run_topic_global_or_untagged_reach_the_lead(repo):
    run_id, conn = single(repo, {"claude_lead#1": {"write": {"src/resume.py": V1}}}, docs={
        "docs/handoffs/resume.md": "# Handoff\ntopic: resume\n\nRESUME-HANDOFF-1A next: wire resume\n",
        "docs/handoffs/travel.md": "# Handoff\ntopic: travel\n\nTRAVEL-HANDOFF-2B book flights\n",
        "docs/handoffs/global.md": "# Handoff\n- topic: global\n\nGLOBAL-HANDOFF-3C repo rules\n",
        "docs/handoffs/other-run.md": "# Handoff\nrun: r-999999999999\ntopic: resume\n\nOTHER-RUN-4D old run\n",
        "docs/handoffs/legacy.md": "# Handoff\n\nLEGACY-HANDOFF-5E untagged\n"})
    assert drive(repo, run_id)["state"] == "done"
    [p] = prompts(repo, run_id)
    assert "RESUME-HANDOFF-1A" in p and "GLOBAL-HANDOFF-3C" in p and "LEGACY-HANDOFF-5E" in p
    assert "TRAVEL-HANDOFF-2B" not in p and "OTHER-RUN-4D" not in p
    pk = max((json.loads(x.read_text()) for x in (repo.root / ".maestro" / "runs" / run_id / "packets").glob("*.json")
              if json.loads(x.read_text())["role"] == "claude_lead"), key=lambda d: len(d["excluded"]))
    reasons = {e["ref"].rsplit("#", 1)[-1]: e["reason"] for e in pk["excluded"] if "#docs/handoffs" in e["ref"]}
    assert reasons == {"docs/handoffs/travel.md": "other_topic", "docs/handoffs/other-run.md": "other_run"}
