"""Read source bytes from Git objects, never from the working tree.

Every call is ``git`` with an argument array (no shell). A locator must be a
plain repo-relative path that names a regular blob at the commit: absolute
paths, ``..``/``.``/empty segments, symlinks (mode 120000), submodules and
paths through a symlinked directory are rejected (MEM-05).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from memory_interface import Trust


class GitSourceError(Exception):
    """A source could not be read or verified from Git (fails closed)."""


_BLOB_MODES = (b"100644", b"100755")


def _env() -> dict[str, str]:
    """Inherited GIT_* variables (GIT_DIR, GIT_OBJECT_DIRECTORY, ...) are dropped, replace refs
    are ignored and system/global config is not read, so only the repo's own objects decide
    what bytes a commit holds. (Grafts only rewrite parents; tree/blob reads are unaffected.)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def git(repo: str | Path, *args: str) -> bytes:
    try:
        p = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False, timeout=60, env=_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitSourceError(f"git unavailable: {type(e).__name__}") from None
    if p.returncode != 0:
        raise GitSourceError(p.stderr.decode("utf-8", "replace").strip()[:200] or "git failed")
    return p.stdout


def check_locator(locator: str) -> str:
    if (not isinstance(locator, str) or not locator or locator.startswith("/") or "\\" in locator
            or "\x00" in locator or any(p in ("", ".", "..") for p in locator.split("/"))):
        raise GitSourceError("invalid locator")
    return locator


def resolve_commit(repo: str | Path, rev: str) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise GitSourceError("invalid commit")
    return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", rev + "^{commit}").decode().strip()


def read_blob(repo: str | Path, commit: str, locator: str) -> bytes:
    """Exact bytes of ``locator`` at ``commit`` (a full SHA from ``resolve_commit``)."""
    check_locator(locator)
    entries = [e for e in git(repo, "ls-tree", "-z", "--full-tree", commit, "--", locator).split(b"\0") if e]
    if len(entries) != 1:
        raise GitSourceError("locator not found at commit")
    meta, _, path = entries[0].partition(b"\t")
    mode, kind, sha = meta.split(b" ")
    if path.decode("utf-8", "replace") != locator or kind != b"blob" or mode not in _BLOB_MODES:
        raise GitSourceError("locator is not a regular file at commit (symlink/submodule/dir)")
    return git(repo, "cat-file", "blob", sha.decode())


def read_verified(repo: str | Path, commit: str, locator: str, sha256: str) -> tuple[str, bytes]:
    """Resolve ``commit`` and return (full sha, bytes) if the bytes hash to ``sha256``."""
    full = resolve_commit(repo, commit)
    data = read_blob(repo, full, locator)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise GitSourceError("sha256 does not match the bytes at commit")
    return full, data


# -- catalog derivation from path conventions -----------------------------------

_RULES = (
    (re.compile(r"docs/decisions/[^/]+\.md"), "decision"),
    (re.compile(r"docs/handoffs/[^/]+\.md"), "handoff"),
    (re.compile(r"docs/memory/(PROJECT|ROADMAP)\.md"), "strategic"),
    (re.compile(r"docs/memory/ARCHITECTURE\.md"), "architectural"),
    (re.compile(r"docs/memory/knowledge/.+\.md"), "knowledge"),
    (re.compile(r"docs/memory/lessons/.+\.md"), "episodic"),
)


def catalog_from_docs(repo_root: str | Path, commit: str, policy: dict) -> list[dict]:
    """Catalog records (no content) for convention paths at ``commit``.

    ``policy``: ``scope`` and ``allowed_destinations`` (lists, required),
    optional ``trust`` ({kind: trust}), ``default_trust`` (default
    ``observed``; never ``user_decision`` unless the policy says so) and
    ``project_id``. Decisions keep their filename stem as source_id; other
    files use their path under ``docs/`` without ``.md``. Revision is 1:
    bumping revisions against an existing catalog is the caller's job.
    """
    full = resolve_commit(repo_root, commit)
    trust_by_kind = dict(policy.get("trust", {}))
    default_trust = policy.get("default_trust", Trust.OBSERVED.value)
    out = []
    for entry in git(repo_root, "ls-tree", "-r", "-z", "--full-tree", full, "--", "docs").split(b"\0"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, kind_, sha = meta.split(b" ")
        path = raw_path.decode("utf-8")
        kind = next((k for rx, k in _RULES if rx.fullmatch(path)), None)
        if kind is None or kind_ != b"blob" or mode not in _BLOB_MODES:
            continue
        data = git(repo_root, "cat-file", "blob", sha.decode())
        text = data.decode("utf-8", "replace")
        title = next((ln.lstrip("#").strip() for ln in text.splitlines() if ln.startswith("# ")), None)
        stem = path.rsplit("/", 1)[1][:-3]
        trust = trust_by_kind.get(kind, default_trust)
        Trust(trust)  # validate
        rec = {
            "source_id": stem if kind == "decision" else path[len("docs/"):-3],
            "revision": 1, "kind": kind, "title": title or stem, "locator": path,
            "sha256": hashlib.sha256(data).hexdigest(), "trust": trust,
            "scope": list(policy["scope"]), "allowed_destinations": list(policy["allowed_destinations"]),
            "status": "active", "supersedes": None, "provenance": {"base_sha": full},
        }
        if "project_id" in policy:
            rec["project_id"] = policy["project_id"]
        out.append(rec)
    return out
