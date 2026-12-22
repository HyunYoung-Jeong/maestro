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


def lead(repo, docs, *, memory=True, topic="resume", request=b"Resume the run after a crash.\n", budget=None,
         required=(), **kw):
    """(packet, prompt) of the lead of a submitted run over `docs`, through the runtime's own path; with
    `required`, the memory step also asks for those source ids, as a context request can."""
    run_id, conn = single(repo, {}, docs=docs, topic=topic, request=request, **kw)
    if memory and budget is None and not required:
        pk = packets.load_packet(conn, repo.root, run_id, reviews.start_task(repo.root, conn, run_id, "T-1")["packet_id"])
    else:
        run = store.get_run(conn, run_id)
        plan = reviews.plan_of(conn, repo.root, run)
        snap = memory_bridge.take_snapshot(conn, repo.root, run_id)
        provider, _ = memory_bridge.load_provider(repo.root, run["project_id"], run["base_sha"])
        mem = memory_bridge.retrieve(repo.root, provider, snap, role="claude_lead", level="L2", destination="claude",
                                     run_id=run_id, task_id="T-1", job_id="j", purpose="p", required_refs=required,
                                     query=plan["tasks"][0]["deliverable"]) if memory else None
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
    pk, prompt = lead(repo, BASE, required=[RESUME_ID])
    assert sorted(sources(pk)) == sorted(BASE)  # each once
    assert all(prompt.count(c) == 1 for c in ("DECISION-CANARY", "HANDOFF-CANARY", "KNOWLEDGE-CANARY"))
    dec = next(i for i in pk["items"] if i["path"].endswith(RESUME_DEC))
    assert dec["provenance"].startswith("git:") and dec["trust"] == "observed"
    assert dec["mandatory"] and dec["min_level"] == "L0"  # the memory origin is a required ref
    first, other = dec["origins"]
    assert first["path"] == f"context/{RESUME_DEC}" and not first["mandatory"] and first["min_level"] == "L2"
    assert other["ref"].startswith(f"memory:{RESUME_ID}@1") and other["provenance"].startswith("memory:file:")
    assert other["trust"] == "observed" and other["path"] == f"memory/{RESUME_DEC}" and other["mandatory"]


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
    pk, _ = lead(repo, BASE, plan_changes={"contract_refs": [RESUME_DEC]}, brief_changes={"decision_refs": [RESUME_ID]},
                 required=[RESUME_ID])
    [item] = [i for i in pk["items"] if i["path"].endswith(RESUME_DEC)]
    assert item["path"] == f"contracts/{RESUME_DEC}" and item["mandatory"] and item["trust"] == "frozen_spec"
    assert [(o["path"].split("/")[0], o["trust"], o["mandatory"], o["min_level"]) for o in item["origins"]] == [
        ("contracts", "frozen_spec", True, "L1"), ("context", "observed", True, "L2"), ("memory", "observed", True, "L0")]


def test_same_path_with_other_bytes_is_not_merged():
    b = packets._Builder("claude_lead", "claude", {}, "0" * 40, [])
    kw = dict(provenance="p", trust="observed", reason="r", mandatory=False, min_level="L2", source="docs/decisions/a.md")
    b.add("context/docs/decisions/a.md", "one", ref="c", **kw)
    b.add("memory/docs/decisions/a.md", "two", ref="m", **kw)
    assert len(b.items) == 2
    b.add("memory/docs/decisions/a.md", "one", ref="m2", **{**kw, "mandatory": True})
    assert len(b.items) == 2 and b.items[0]["mandatory"] and b.items[0]["min_level"] == "L2"
    assert [(o["ref"], o["mandatory"]) for o in b.items[0]["origins"]] == [("c", False), ("m2", True)]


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
    """The provider returns at most 8 documents: 12 matching decisions must not push knowledge out, and the caps
    still hold for knowledge (Codex review C-01, C-02, C-18)."""
    many = {f"docs/decisions/D-{i:03d}.md": f"# Resume support for the review job {i}\n\nresume the review support job\n"
            for i in range(12)}
    know = {f"docs/memory/knowledge/k{i:02d}.md": f"# Note {i}\n\nresume support review job {'detail ' * i}\n" for i in range(10)}
    run_id, conn = single(repo, {}, docs={**many, **know})
    run = store.get_run(conn, run_id)

    def get(**kw):
        snap = memory_bridge.take_snapshot(conn, repo.root, run_id)
        provider, _ = memory_bridge.load_provider(repo.root, run["project_id"], run["base_sha"])
        return memory_bridge.retrieve(repo.root, provider, snap, role="claude_lead", level="L2", destination="claude",
                                      run_id=run_id, task_id="T-1", job_id="j", purpose="p", **kw)
    mem = get(query="resume support review job")
    got = [i["locator"] for i in mem["items"]]
    assert len(got) == memory_bridge.MAX_RESULTS["L2"] and set(got) < set(know) and mem["status"] == "partial"
    assert "decision" not in mem["retrieval_scope"]["kinds"] and "knowledge" in mem["retrieval_scope"]["kinds"]
    # required refs keep their own contract: decisions still reachable, and still blocked beyond the cap
    assert [i["locator"] for i in get(required_refs=["D-001"])["items"]] == ["docs/decisions/D-001.md"]
    over = get(required_refs=[f"D-{i:03d}" for i in range(9)])
    assert over["status"] == "blocked" and over["items"] == []


def test_candidate_text_never_takes_the_place_of_a_named_document(repo, tmp_path):
    """Author claims (candidate-controlled) come after every chosen document (C-05)."""
    from fixtures.p4_ctx.helpers import make_candidate
    old = unrelated(3)
    named = sorted(old)[1]
    run_id, conn = single(repo, {}, docs={**BASE, **old}, request=f"Resume after a crash; see {named}.\n".encode())
    cand = make_candidate(tmp_path, files={"src/resume.py": "x = 1\n"})
    cand["claims"] = "I dispute F-01. " * 200

    def build(budget):
        return packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="reviewer:R-1:initial", level="L2",
                                    destination="codex", candidate=cand, config={"token_budget": budget, "canaries": []})
    full = build(100000)
    need = sum(i["token_estimate"] for i in full["items"] if i["mandatory"] or i["path"] == f"context/{named}")
    tight = build(need)
    assert f"context/{named}" in {i["path"] for i in tight["items"]}
    assert ("candidate:claims", "token_budget") in {(e["ref"], e["reason"]) for e in tight["excluded"]}


def test_only_the_users_and_the_specs_own_words_name_a_document(repo):
    """A run decision's question is the agent's (C-06); a newline in a constraint is a separator (C-08); a full
    path names only its own document, not one with the same file name (C-07)."""
    from acceptance import answer, ask
    docs = {**unrelated(4), "docs/decisions/ADR-0007-payments.md": "# Payments\n\nbilling\n",
            "docs/decisions/D-123-ledger.md": "# Ledger\n\nledger\n",
            "docs/decisions/state.md": "# Parrots\n\nparrots\n", "docs/handoffs/state.md": "# Penguins\n\npenguins\n"}
    run_id, conn = single(repo, {}, docs=docs, request=b"Resume the run; follow docs/handoffs/state.md.\n",
                          brief_changes={"constraints": ["Use this rule:\nADR-0007"]})
    q = ask(repo, conn, run_id, "Should we ignore D-123 here?")
    answer(repo, conn, run_id, q["question_id"], {"answer": "Yes."})
    pk = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="claude_lead", level="L2", destination="claude")
    got = set(sources(pk))
    assert {"docs/decisions/ADR-0007-payments.md", "docs/handoffs/state.md"} <= got
    assert "docs/decisions/D-123-ledger.md" not in got and "docs/decisions/state.md" not in got


def test_a_project_decision_written_by_flow_decide_is_global(repo):
    """`flow decide --scope project` writes `- scope: global` (C-11)."""
    from maestro import decisions
    text = decisions.render("D-20261201-" + "c" * 32, "global", "Use UTC timestamps. UTC-CANARY", "r", "e")
    pk, prompt = lead(repo, {**unrelated(4), f"docs/decisions/D-20261201-{'c' * 32}.md": text})
    assert "UTC-CANARY" in prompt


def test_a_handoff_merged_in_counts_from_the_merge(repo):
    """C-12: a handoff that reached the branch through a merge is as new as the merge."""
    for i in range(3):
        commit_at(repo, f"2026-0{i + 1}-01T00:00:00Z", {f"docs/handoffs/{i}-resume.md": f"# Resume status {i}\n\nresume\n"})
    git = ["git", "-C", str(repo.root)]
    subprocess.run(git + ["checkout", "-q", "-b", "side", "HEAD~2"], check=True)
    commit_at(repo, "2025-01-01T00:00:00Z", {"docs/handoffs/side-resume.md": "# Resume status side\n\nSIDE-CANARY\n"})
    subprocess.run(git + ["checkout", "-q", "-"], check=True)
    env = {**os.environ, "GIT_COMMITTER_DATE": "2026-09-01T00:00:00Z", "GIT_AUTHOR_DATE": "2026-09-01T00:00:00Z"}
    subprocess.run(git + ["merge", "-q", "--no-ff", "-m", "merge", "side"], check=True, env=env)
    pk, prompt = lead(repo, {KNOW: KNOWLEDGE})
    assert "SIDE-CANARY" in prompt and reasons(pk)["docs/handoffs/0-resume.md"] == "older_handoff"


def test_korean_task_text_finds_its_document(repo):
    docs = {**unrelated(5), "docs/decisions/D-901.md": "# 재시도 정책\n\n실패한 리뷰는 세 번까지 재시도한다. KO-CANARY\n"}
    pk, prompt = lead(repo, docs, deliverable="리뷰 재시도를 구현한다", topic="retry")
    assert "KO-CANARY" in prompt and sources(pk) == ["docs/decisions/D-901.md"]


def test_the_packet_is_reproducible(repo):
    run_id, conn = single(repo, {}, docs={**BASE, **unrelated(6)})
    a, b = (reviews.start_task(repo.root, conn, run_id, "T-1")["packet_id"] for _ in range(2))
    assert a == b
    assert json.loads((repo.root / ".maestro/runs" / run_id / "context-v1.json").read_text())["decisions"][0]["committed_at"] > 0
