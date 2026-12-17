"""MEM-10: the shared contract suite, unchanged, against HierarchicalMemoryProvider."""

import tempfile
from pathlib import Path

import pytest

from memory_interface.contract import CONTRACT_CHECKS, run_contract
from semantic_memory import HierarchicalMemoryProvider
from test_contract_file import _ROOT, commit_files, new_repo


def build(fixture: dict, root: Path, **kwargs):
    """test_contract_file.build for the tree provider: one Git repo per project, seeded."""
    by_project: dict[str, list[dict]] = {}
    for rec in fixture["sources"]:
        by_project.setdefault(rec["project_id"], []).append(rec)
    repos = {pid: new_repo(root / f"repo-{i}") for i, pid in enumerate(sorted(by_project))}
    p = HierarchicalMemoryProvider(repos, root / "state", **kwargs)
    for pid, recs in by_project.items():
        sha = commit_files(repos[pid], {r["locator"]: r["content"] for r in recs}, "seed")
        links = [(lk["from"], lk["to"]) for lk in fixture.get("links", []) if lk["project_id"] == pid]
        p.seed(pid, sha, recs, links)

    def stage(record: dict) -> str:
        sha = commit_files(repos[record["project_id"]], {record["locator"]: record["content"]},
                           f"{record['source_id']}@{record['revision']}")
        return p.stage(record, sha)

    return p, stage, repos


def make(fx, **kwargs):
    p, stage, _ = build(fx, Path(tempfile.mkdtemp(dir=_ROOT.name)), **kwargs)
    return p, stage


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda c: c.__name__)
def test_contract(check):
    check(make)


def test_run_contract_without_pytest_and_with_tight_settings():
    assert run_contract(make) == []
    tight = {"beam_width": 1, "max_depth": 2, "max_children": 2, "max_visited": 4}
    assert run_contract(lambda fx: make(fx, tree=tight)) == []
    assert run_contract(lambda fx: make(fx, tree={"fallback": False})) == []
