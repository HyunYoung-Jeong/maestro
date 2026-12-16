"""MEM-10: the shared contract suite against FileMemoryProvider on real temp Git repos."""

import subprocess
import tempfile
from pathlib import Path

import pytest

from memory_interface.contract import CONTRACT_CHECKS, run_contract
from semantic_memory import FileMemoryProvider

_ROOT = tempfile.TemporaryDirectory(prefix="maestro-sm-")  # removed at interpreter exit
_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo, *args) -> str:
    return subprocess.run([*_GIT, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit_files(repo: Path, files: dict[str, str | bytes], msg="c") -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def new_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q")
    return root


def build(fixture: dict, root: Path, **kwargs):
    """Fixture -> one Git repo per project, seeded provider, and a stage() that commits."""
    by_project: dict[str, list[dict]] = {}
    for rec in fixture["sources"]:
        by_project.setdefault(rec["project_id"], []).append(rec)
    repos = {pid: new_repo(root / f"repo-{i}") for i, pid in enumerate(sorted(by_project))}
    p = FileMemoryProvider(repos, root / "state", **kwargs)
    for pid, recs in by_project.items():
        sha = commit_files(repos[pid], {r["locator"]: r["content"] for r in recs}, "seed")
        links = [(lk["from"], lk["to"]) for lk in fixture.get("links", []) if lk["project_id"] == pid]
        p.seed(pid, sha, recs, links)

    def stage(record: dict) -> str:
        sha = commit_files(repos[record["project_id"]], {record["locator"]: record["content"]},
                           f"{record['source_id']}@{record['revision']}")
        return p.stage(record, sha)

    return p, stage, repos


def make(fx):
    root = Path(tempfile.mkdtemp(dir=_ROOT.name))
    p, stage, _ = build(fx, root)
    return p, stage


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda c: c.__name__)
def test_contract(check):
    check(make)


def test_run_contract_without_pytest():
    assert run_contract(make) == []


def test_contract_also_passes_with_single_tokenizers():
    for toks in (("unicode61",), ("trigram",)):
        def make_tok(fx, toks=toks):
            p, stage, _ = build(fx, Path(tempfile.mkdtemp(dir=_ROOT.name)), tokenizers=toks)
            return p, stage
        assert run_contract(make_tok) == [], toks
