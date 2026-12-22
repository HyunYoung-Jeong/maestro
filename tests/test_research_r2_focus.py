"""R2 (ADR-0023): a review-policy class may carry `focus` lines that the reviewer prompt adds; without them the
prompt is byte-identical. `[context] extra_dirs` adds project documents (e.g. docs/experiments) to the
context bundle. Fake adapters at the model boundary; real policy freeze, packets and Git."""

import json

import pytest

from maestro import MaestroError, context, prompts, review_routing, specialists

from acceptance import drive, single

FOCUS = ["data leakage between train and test", "multiple comparisons are corrected"]
POLICY = """schema_version: 1
default_class: analysis
classes:
  analysis:
    min_slots:
      - {mode: independent, phases: [initial]}
    isolation: materialized_packet
    reveal: after_all_initial
    focus:
""" + "".join(f'      - "{f}"\n' for f in FOCUS) + "rules: []\n"


def _reviewer_prompts(repo, run_id):
    d = repo.root / ".maestro" / "runs" / run_id / "reviews"
    return [p.read_text("utf-8") for p in sorted(d.rglob("prompt.txt"))]


def test_focus_reaches_the_reviewer_prompt_and_is_frozen(repo):
    def before(run_id):
        repo.write("orchestration/review-policy.yaml", POLICY)
        repo.commit("orchestration/review-policy.yaml", msg="policy")
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, before_submit=before)
    assert drive(repo, run_id)["state"] == "done"
    frozen = json.loads((repo.root / ".maestro" / "runs" / run_id / "review-policy-v1.json").read_text())
    assert frozen["policy"]["classes"]["analysis"]["focus"] == FOCUS
    (p,) = _reviewer_prompts(repo, run_id)
    assert "review policy also asks" in p and all(f"- {f}\n" in p for f in FOCUS)
    assert p.index("review policy also asks") < p.index("Return only the findings JSON")


def test_without_focus_the_prompt_is_unchanged(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}})
    assert drive(repo, run_id)["state"] == "done"
    (p,) = _reviewer_prompts(repo, run_id)
    assert "review policy also asks" not in p
    pk = {"items": [{"path": "a", "trust": "observed", "reason": "r"}], "instructions": "I"}
    assert prompts.reviewer(pk) == prompts.reviewer(pk, []) and \
        prompts.phase_reviewer(pk, "reveal") == prompts.phase_reviewer(pk, "reveal", ())
    assert "- x\n" in prompts.phase_reviewer(pk, "reveal", ["x"])


def test_focus_of_a_scope():
    frozen = {"task_classes": {"T-1": ["a", "b"], "T-2": ["b"]},
              "policy": {"classes": {"a": {"focus": ["p", "q"]}, "b": {"focus": ["q", "r"]}}}}
    assert review_routing.focus(frozen, "T-1") == ["p", "q", "r"]
    assert review_routing.focus(frozen, "T-2") == ["q", "r"]
    assert review_routing.focus(frozen, "integration") == ["p", "q", "r"]   # mode C: every task's classes
    frozen["policy"]["classes"] = {"a": {}, "b": {}}
    assert review_routing.focus(frozen, "T-1") == []


@pytest.mark.parametrize("focus", ["one string", [], [""], ["a\nb"], ["x" * 301], [f"f{i}" for i in range(13)], [1]])
def test_bad_focus_is_refused(focus):
    doc = {"schema_version": 1, "default_class": "c", "classes": {"c": {
        "min_slots": [{"mode": "independent", "phases": ["initial"]}], "isolation": "materialized_packet",
        "reveal": "after_all_initial", "focus": focus}}}
    with pytest.raises(MaestroError) as e:
        review_routing.validate_policy(doc)
    assert e.value.code == "invalid_review_policy"


def test_fixed_phrases_are_domain_neutral():
    text = open(specialists.__file__, encoding="utf-8").read()
    assert "software run" not in text and "coding agents" not in text


def test_extra_dirs_join_the_bundle_and_the_lead_packet(repo):
    repo.write("docs/experiments/E-001-baseline.md", "# E-001 baseline\nresume fit rmse 0.125 (canary)\n")
    repo.write("docs/decisions/ADR-0001-x.md", "# ADR-0001\nanything\n")
    repo.commit("docs", msg="docs")

    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}},
                          request=b"Resume the run after a crash; see docs/experiments/E-001-baseline.md.\n",
                          extra_checks='\n[context]\nextra_dirs = ["docs/experiments/"]\n')
    bundle = json.loads((repo.root / ".maestro" / "runs" / run_id / "context-v1.json").read_text())
    assert [d["path"] for d in bundle["documents"]] == ["docs/experiments/E-001-baseline.md"]
    assert bundle["documents"][0]["committed_at"] > 0
    assert drive(repo, run_id)["state"] == "done"
    lead = (repo.root / ".maestro" / "runs" / run_id / "lead" / "T-1" / "attempts")
    (prompt,) = [p.read_text() for p in lead.glob("*/prompt.txt")]
    assert "docs/experiments/E-001-baseline.md" in prompt and "rmse 0.125" in prompt


def test_without_extra_dirs_the_bundle_has_no_documents_key(repo):
    run_id, _ = single(repo, {})
    bundle = json.loads((repo.root / ".maestro" / "runs" / run_id / "context-v1.json").read_text())
    assert set(bundle) == {"schema_version", "run_id", "context_version", "base_sha", "topic", "decisions",
                           "handoffs"}


@pytest.mark.parametrize("dirs", ["docs/x", ["../up"], ["/abs"], ["docs/decisions"], ["docs/decisions/sub"],
                                  ["docs"], ["a", "a/b"], ["a b"], [f"d{i}" for i in range(9)], [""]])
def test_bad_extra_dirs_are_refused(dirs):
    with pytest.raises(MaestroError) as e:
        context.extra_dirs({"context": {"extra_dirs": dirs}})
    assert e.value.code == "invalid_config"
    assert context.extra_dirs({}) == [] and context.extra_dirs({"context": {"extra_dirs": ["docs/experiments/"]}}) \
        == ["docs/experiments"]
