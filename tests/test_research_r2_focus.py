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


def test_focus_is_frozen_per_task():
    assert review_routing.focus({"task_focus": {"T-1": ["p"]}}, "T-1") == ["p"]
    assert review_routing.focus({"task_classes": {"T-1": ["routine"]}}, "T-1") == []   # no focus: no key


@pytest.mark.parametrize("focus", ["one string", [], [""], ["a\nb"], ["x" * 301], [f"f{i}" for i in range(13)], [1],
                                   ["a\rb"], ["a\x00b"], ["a\u2028b"], ["\ud800"], ["a\x85b"]])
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
                                  ["docs"], ["a", "a/b"], ["a b"], [f"d{i}" for i in range(9)], [""],
                                  ["docs/memory"], ["docs/memory/knowledge"], ["docs/x\n"]])
def test_bad_extra_dirs_are_refused(dirs):
    with pytest.raises(MaestroError) as e:
        context.extra_dirs({"context": {"extra_dirs": dirs}})
    assert e.value.code == "invalid_config"
    assert context.extra_dirs({}) == [] and context.extra_dirs({"context": {"extra_dirs": ["docs/experiments/"]}}) \
        == ["docs/experiments"]


@pytest.mark.parametrize("table", [True, ["docs/experiments"], {"extra_dirs": ["d"], "other": 1}])
def test_a_context_value_that_is_not_the_table_is_refused(table):
    with pytest.raises(MaestroError) as e:
        context.extra_dirs({"context": table})
    assert e.value.code == "invalid_config"


# --- Codex review of R2: regressions -------------------------------------------------------------------------

def _policy(*classes, rules=""):
    body = "".join(f"""  {name}:
    min_slots:
      - {{mode: independent, phases: [initial]}}
    isolation: materialized_packet
    reveal: after_all_initial
""" + (f"    focus: {json.dumps(lines)}\n" if lines else "") for name, lines in classes)
    return f"schema_version: 1\ndefault_class: {classes[0][0]}\nclasses:\n{body}rules: {rules or '[]'}\n"


def test_a_focus_line_with_a_canary_refuses_the_submit(repo):
    from acceptance import configure
    repo.write("orchestration/review-policy.yaml", _policy(("c", ["look for canaryQ7z leaks"])))
    repo.commit("orchestration/review-policy.yaml", msg="policy")
    configure(repo, {}, extra_config='\n[packets]\ncanaries = ["canaryQ7z"]\n')
    run_id = repo.flow("new", "--topic", "x")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"Do it.\n")
    brief = repo.json_file("brief-v2.json", run_id=run_id)
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id)
    import io
    import sys as _sys
    from maestro.cli import main
    repo._capsys.readouterr()
    code = main(["submit", run_id, "--brief", str(repo.save("brief.json", brief)), "--plan",
                 str(repo.save("plan.json", plan))])
    out = json.loads(repo._capsys.readouterr().out)
    assert code == 1 and out["error"]["code"] == "invalid_review_policy" and "canaryQ7z" not in json.dumps(out)


def test_repeats_inside_a_class_are_dropped(repo):
    def before(run_id):
        repo.write("orchestration/review-policy.yaml", _policy(("c", ["units", "units", "seeds"])))
        repo.commit("orchestration/review-policy.yaml", msg="policy")
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, before_submit=before)
    frozen = json.loads((repo.root / ".maestro" / "runs" / run_id / "review-policy-v1.json").read_text())
    assert frozen["task_focus"] == {"T-1": ["units", "seeds"]}


def test_mode_c_the_integrators_reviewer_gets_every_tasks_focus(repo):
    from test_p7_parallel import setup_c
    repo.write("orchestration/review-policy.yaml", _policy(
        ("routine", []), ("a", ["A-point"]), ("b", ["B-point"]),
        rules="[{paths: [src/a/], class: a}, {paths: [src/b/], class: b}]"))
    repo.commit("orchestration/review-policy.yaml", msg="policy")
    run_id, conn = setup_c(repo, {"claude_lead": {"write": {"src/a/a.py": "A = 1\n"}},
                                  "codex_lead": {"write": {"src/b/b.py": "B = 1\n"}}})
    from acceptance import drive as go
    assert go(repo, run_id)["state"] == "done"
    d = repo.root / ".maestro" / "runs" / run_id / "reviews"
    t1 = [p.read_text() for p in (d / "T-1").rglob("prompt.txt")]   # T-1: Claude's task, Claude integrates
    t2 = [p.read_text() for p in (d / "T-2").rglob("prompt.txt")]
    assert t1 and all("- A-point" in p and "- B-point" in p for p in t1)
    assert t2 and all("- B-point" in p and "A-point" not in p for p in t2)


def test_extra_dirs_are_read_recursively_without_links(repo):
    import os
    repo.write("docs/ledger/2026/E-1.md", "# E-1 nested\n")
    repo.write("docs/ledger/E-0.md", "# E-0\n")
    os.symlink("E-0.md", repo.root / "docs/ledger/link.md")
    repo.write("docs/handoffs-ledger/H.md", "# not a handoff\n")
    repo.commit("docs", msg="ledger")
    b = context.build_context(repo.root, context.resolve_base(repo.root), "r-x", 1, None,
                              ["docs/ledger", "docs/handoffs-ledger"])
    assert [d["path"] for d in b["documents"]] == ["docs/ledger/2026/E-1.md", "docs/ledger/E-0.md",
                                                   "docs/handoffs-ledger/H.md"]
    assert b["handoffs"] == []


def test_too_many_focus_lines_for_one_task_refuse_the_plan(tmp_path):
    (tmp_path / "orchestration").mkdir()
    policy = {"classes": {f"c{k}": {"focus": [f"c{k} line {i}" for i in range(12)]} for k in range(3)}}
    plan = {"mode": "claude_lead", "tasks": [{"task_id": "T-1", "owner": "claude"}], "integration": {"owner": "claude"}}
    with pytest.raises(MaestroError) as e:
        review_routing._task_focus(tmp_path, policy, plan, {"T-1": ["c0", "c1", "c2"]})
    assert e.value.code == "invalid_plan"
    assert len(review_routing._task_focus(tmp_path, policy, plan, {"T-1": ["c0", "c1"]})["T-1"]) == 24
