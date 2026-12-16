"""Git access and the run context bundle (`context-vN.json`).

The bundle is read from the git object database at `base_sha`, never from the working tree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import MaestroError
from .artifacts import sha256

CONTEXT_DIRS = ("docs/decisions", "docs/handoffs")


def git(root: Path, *args: str, text: bool = True):
    """stdout of git. Text is decoded as UTF-8 without universal-newline translation, so a CR in
    a NUL-delimited path stays a CR (never aliased to LF); undecodable bytes stay distinct."""
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if proc.returncode != 0:
        raise MaestroError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}", code="git_error")
    return proc.stdout.decode("utf-8", "surrogateescape") if text else proc.stdout


def project_root(cwd: Path) -> Path:
    try:
        return Path(git(cwd, "rev-parse", "--show-toplevel").strip())
    except MaestroError:
        raise MaestroError(f"{cwd} is not inside a git repository", code="not_a_git_repo") from None


def resolve_base(root: Path, ref: str = "HEAD") -> str:
    proc = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
                           "--end-of-options", f"{ref}^{{commit}}"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        hint = " (the repository has no commits yet; make an initial commit first)" if ref == "HEAD" else ""
        raise MaestroError(f"cannot resolve base ref {ref!r}{hint}", code="no_base_commit", ref=ref)
    return proc.stdout.strip()


def _entries(root: Path, sha: str, directory: str) -> list[dict]:
    out = git(root, "ls-tree", "-z", sha, "--", f"{directory}/")
    items = []
    for rec in filter(None, out.split("\0")):
        meta, path = rec.split("\t", 1)
        _mode, kind, oid = meta.split()
        if kind != "blob" or not path.endswith(".md"):
            continue
        data = git(root, "cat-file", "blob", oid, text=False)
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise MaestroError(f"{path} at {sha} is not valid UTF-8", code="context_error") from None
        items.append({"id": Path(path).stem, "path": path, "sha256": sha256(data), "content": content})
    return sorted(items, key=lambda i: i["path"])


def build_context(root: Path, base_sha: str, run_id: str, version: int, topic: str | None) -> dict:
    # ponytail: includes every decision/handoff at base_sha; topic/global filtering waits for
    # the decision record format (P3+).
    return {
        "schema_version": 1,
        "run_id": run_id,
        "context_version": version,
        "base_sha": base_sha,
        "topic": topic,
        "decisions": _entries(root, base_sha, CONTEXT_DIRS[0]),
        "handoffs": _entries(root, base_sha, CONTEXT_DIRS[1]),
    }
