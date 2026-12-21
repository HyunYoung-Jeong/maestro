"""Which project documents reach a packet and in what order (ADR-0021): one copy per document whatever path
brought it, documents of the task before unrelated ones, and retrieved knowledge never starved by the bundle."""

import json
import os
import subprocess

import pytest

from acceptance import single
from maestro import context, memory_bridge, packets, prompts, reviews, store

KNOW = "docs/memory/knowledge/resume-support.md"
KNOWLEDGE = "# Resume support\n\nresume support keeps the review job: KNOWLEDGE-CANARY\n"
RESUME_ID = "D-20261206-8b4c0ac88ef64be895e098d6f5adc20e"
RESUME_DEC = f"docs/decisions/{RESUME_ID}.md"
BASE = {KNOW: KNOWLEDGE,
        RESUME_DEC: "# Resume keeps the review job\n\nA resumed run reuses its review job. DECISION-CANARY\n",
        "docs/handoffs/resume-work.md": "# Resume work\n\nnext: wire resume into the review job. HANDOFF-CANARY\n"}
SUBJECTS = ("invoice export", "avatar upload", "tax tables", "email digest", "map tiles", "coupon codes", "chat emoji",
            "font loading", "csv import", "audio player", "tour booking", "dark theme", "seat picker", "news feed",
            "photo crop", "gift cards", "search box", "wish list", "price alerts", "store hours")
FILLER = "The {0} screen keeps its own table and its own page. Its owner reviews every change to the {0} rules. "


def unrelated(n=20, size=4800):
    """n old decisions without metadata about other parts of the product, sorting before the relevant one."""
    return {f"docs/decisions/D-{i:03d}-{s.replace(' ', '-')}.md":
            f"# Decision about {s}\n\n" + (FILLER.format(s) * 100)[:size] + "\n" for i, s in enumerate(SUBJECTS[:n])}


def lead(repo, docs, *, memory=True, topic="resume", request=b"Resume the run after a crash.\n", budget=None, **kw):
    """(packet, prompt) of the lead of a submitted run over `docs`, through the runtime's own path."""
    run_id, conn = single(repo, {}, docs=docs, topic=topic, request=request, **kw)
    if memory and budget is None:
        pk = packets.load_packet(conn, repo.root, run_id, reviews.start_task(repo.root, conn, run_id, "T-1")["packet_id"])
    else:
        run = store.get_run(conn, run_id)
        plan = reviews.plan_of(conn, repo.root, run)
        mem = reviews._memory(conn, repo.root, run, role="claude_lead", level="L2", destination="claude", task_id="T-1",
                              job_id="j", query=plan["tasks"][0]["deliverable"]) if memory else None
        cfg = packets.load_config(repo.root)
        pk = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="claude_lead", level="L2",
                                  destination="claude", memory=mem, config={**cfg, "token_budget": budget or 24000})
        assert pk["status"] == "ready", pk
    task = reviews.plan_of(conn, repo.root, store.get_run(conn, run_id))["tasks"][0]
    return pk, prompts.lead(pk, task, [])


def sources(pk):
    """Repository path of every packet item that came from a project document."""
    return [i["path"].split("/", 1)[1] for i in pk["items"] if i["path"].split("/")[0] in ("context", "memory", "contracts")]


def reasons(pk):
    return {e["path"].split("/", 1)[1]: e["reason"] for e in pk["excluded"] if e.get("path")}


def test_a_document_from_bundle_and_memory_is_delivered_once_with_both_origins(repo):
    pk, prompt = lead(repo, BASE)
    assert sorted(sources(pk)) == sorted(BASE)  # each once
    assert all(prompt.count(c) == 1 for c in ("DECISION-CANARY", "HANDOFF-CANARY", "KNOWLEDGE-CANARY"))
    dec = next(i for i in pk["items"] if i["path"].endswith(RESUME_DEC))
    assert dec["provenance"].startswith("git:") and dec["trust"] == "observed" and not dec["mandatory"]
    [other] = dec["duplicates"]
    assert other["ref"].startswith(f"memory:{RESUME_ID}@1") and other["provenance"].startswith("memory:file:")
    assert other["trust"] == "observed" and other["path"] == f"memory/{RESUME_DEC}" and other["reason"]


def test_twenty_unrelated_decisions_neither_grow_the_prompt_nor_drop_the_knowledge(repo, tmp_path):
    old = unrelated()
    pk, prompt = lead(repo, {**BASE, **old})
    assert "KNOWLEDGE-CANARY" in prompt and "DECISION-CANARY" in prompt and "HANDOFF-CANARY" in prompt
    assert sorted(sources(pk)) == sorted(BASE)
    assert {p for p, r in reasons(pk).items() if r == "low_relevance"} == set(old)
    # the lead is told what was left out and where to read it, not given the text
    assert all(p in prompt for p in old) and "keeps its own table" not in prompt
    assert len(prompt) < 8000


def test_knowledge_survives_a_bundle_of_relevant_decisions_larger_than_the_budget(repo):
    many = {f"docs/decisions/D-{i:03d}-resume-{i}.md":
            f"# Resume the review job, part {i}\n\n" + "resume keeps the review job after a crash. " * 110 + "\n"
            for i in range(30)}
    pk, prompt = lead(repo, {**BASE, **many, KNOW: KNOWLEDGE + "resume support detail. " * 300})  # no gap filler
    assert "KNOWLEDGE-CANARY" in prompt and pk["token_estimate"]["value"] <= pk["token_estimate"]["budget"]
    assert "token_budget" in reasons(pk).values()


def test_named_documents_come_first_and_mandatory_ones_are_never_displaced(repo):
    old = unrelated()
    named, must_id = sorted(old)[7], "D-20250101-" + "a" * 32
    must = f"docs/decisions/{must_id}.md"
    same_day = f"docs/decisions/D-20250101-{'b' * 32}.md"  # shares the date of the referenced id, nothing else
    old[must], old[same_day] = "# Ledger\n\n" + "ledger " * 500, "# Parrots\n\nparrots\n"
    pk, prompt = lead(repo, {**BASE, **old}, budget=5000, brief_changes={"decision_refs": [must_id]},
                      request=f"Resume the run after a crash, as {named.rsplit('/', 1)[1][:5]} says.\n".encode())
    got = {i["path"].split("/", 1)[1]: i for i in pk["items"] if i["path"].startswith(("context/", "memory/"))}
    assert got[must]["mandatory"] and got[must]["reason"].startswith("decision named by the brief")
    assert named in got and not got[named]["mandatory"] and same_day not in got
    first_optional = next(i for i in pk["items"] if not i["mandatory"])
    assert first_optional["path"] == f"context/{named}"
    assert {"request.md", "requirements.json", "interfaces.json"} <= {i["path"] for i in pk["items"]}


def test_a_contract_that_is_also_a_decision_and_a_memory_hit_is_one_mandatory_item(repo):
    pk, _ = lead(repo, BASE, plan_changes={"contract_refs": [RESUME_DEC]}, brief_changes={"decision_refs": [RESUME_ID]})
    [item] = [i for i in pk["items"] if i["path"].endswith(RESUME_DEC)]
    assert item["path"] == f"contracts/{RESUME_DEC}" and item["mandatory"] and item["trust"] == "frozen_spec"
    assert {(d["path"].split("/")[0], d["trust"], d["mandatory"]) for d in item["duplicates"]} == {
        ("context", "observed", True), ("memory", "observed", False)}


def test_same_path_with_other_bytes_is_not_merged():
    b = packets._Builder("claude_lead", "claude", {}, "0" * 40, [])
    kw = dict(provenance="p", trust="observed", reason="r", mandatory=False, min_level="L2", source="docs/decisions/a.md")
    b.add("context/docs/decisions/a.md", "one", ref="c", **kw)
    b.add("memory/docs/decisions/a.md", "two", ref="m", **kw)
    assert len(b.items) == 2
    b.add("memory/docs/decisions/a.md", "one", ref="m2", **{**kw, "mandatory": True})
    assert len(b.items) == 2 and b.items[0]["mandatory"] and b.items[0]["duplicates"][0]["ref"] == "m2"


def commit_at(repo, when, files):
    for rel, text in files.items():
        repo.write(rel, text)
    env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
    subprocess.run(["git", "-C", str(repo.root), "add", "--", *files], check=True)
    subprocess.run(["git", "-C", str(repo.root), "commit", "-q", "-m", "docs"], check=True, env=env)


def test_recent_handoffs_win_and_old_ones_are_left_out(repo):
    # names sort against the dates, so only the commit time can give this order
    for i in range(6):
        commit_at(repo, f"2026-0{i + 1}-01T00:00:00Z",
                  {f"docs/handoffs/{'fedcba'[i]}-resume.md": f"# Resume status {i}\n\nresume the review job, state {i}\n"})
    commit_at(repo, "2026-07-01T00:00:00Z", {"docs/handoffs/z-old.md": "# Avatar upload\n\nOLD-UNTAGGED\n"})
    commit_at(repo, "2026-08-01T00:00:00Z", {"docs/handoffs/a-new.md": "# Avatar crop\n\nNEW-UNTAGGED\n"})
    pk, prompt = lead(repo, {KNOW: KNOWLEDGE})
    assert [s for s in sources(pk) if "resume.md" in s] == [f"docs/handoffs/{c}-resume.md" for c in "abc"]
    assert reasons(pk)["docs/handoffs/d-resume.md"] == "older_handoff"
    # of the handoffs nothing ties to the task, only the newest (the project's last state)
    assert "NEW-UNTAGGED" in prompt and reasons(pk)["docs/handoffs/z-old.md"] == "low_relevance"


@pytest.mark.parametrize("level", ["L0", "L1"])
def test_isolation_below_l2_is_unchanged(repo, level):
    run_id, conn = single(repo, {}, docs={**BASE, **unrelated(3)})
    pk = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="codex_reviewer", level=level, destination="codex")
    assert sources(pk) == [] and not reasons(pk)
    assert {"ref": "context-v1.json", "reason": "decisions_and_handoffs_excluded_below_L2", "path": None} in pk["excluded"]


def test_decisions_the_bundle_carries_take_no_retrieval_slot(repo):
    """The provider returns at most 8 documents: 12 matching decisions must not push the knowledge out."""
    many = {f"docs/decisions/D-{i:03d}.md": f"# Resume support for the review job {i}\n\nresume the review support job\n"
            for i in range(12)}
    run_id, conn = single(repo, {}, docs={**many, KNOW: "# Notes\n\nresume quirk: KNOWLEDGE-CANARY " + "x " * 300 + "\n"})
    run = store.get_run(conn, run_id)
    mem = reviews._memory(conn, repo.root, run, role="claude_lead", level="L2", destination="claude", task_id="T-1",
                          job_id="j", query="resume support review job")
    own = [i["locator"] for i in mem["items"] if not i["locator"].startswith(context.CONTEXT_DIRS)]
    assert own == [KNOW] and len(own) <= memory_bridge.MAX_RESULTS["L2"]


def test_korean_task_text_finds_its_document(repo):
    docs = {**unrelated(5), "docs/decisions/D-901.md": "# 재시도 정책\n\n실패한 리뷰는 세 번까지 재시도한다. KO-CANARY\n"}
    pk, prompt = lead(repo, docs, deliverable="리뷰 재시도를 구현한다", topic="retry")
    assert "KO-CANARY" in prompt and sources(pk) == ["docs/decisions/D-901.md"]


def test_the_packet_is_reproducible(repo):
    run_id, conn = single(repo, {}, docs={**BASE, **unrelated(6)})
    a, b = (reviews.start_task(repo.root, conn, run_id, "T-1")["packet_id"] for _ in range(2))
    assert a == b
    assert json.loads((repo.root / ".maestro/runs" / run_id / "context-v1.json").read_text())["decisions"][0]["committed_at"] > 0
