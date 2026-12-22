"""Git access and the run context bundle (`context-vN.json`).

The bundle is read from the git object database at `base_sha`, never from the working tree.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import MaestroError
from .artifacts import sha256

CONTEXT_DIRS = ("docs/decisions", "docs/handoffs")
MAX_EXTRA_DIRS = 8
MEMORY_DIRS = ("docs/memory",)  # memory-managed: reached only through retrieval and its grants
_DIR = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")


def extra_dirs(cfg: dict) -> list[str]:
    """`[context] extra_dirs` (ADR-0023): more repository directories whose `.md` files join the bundle as
    project documents, e.g. ["docs/experiments"]. Relative, no `.`/`..` part, not inside or around the
    fixed directories."""
    table = cfg.get("context", {})
    if not isinstance(table, dict) or set(table) - {"extra_dirs"}:
        raise MaestroError("[context] must be a table with only extra_dirs", code="invalid_config")
    v = table.get("extra_dirs", [])
    if not isinstance(v, list) or len(v) > MAX_EXTRA_DIRS or not all(isinstance(d, str) for d in v):
        raise MaestroError(f"[context] extra_dirs must be a list of at most {MAX_EXTRA_DIRS} directory paths",
                           code="invalid_config")
    out = []
    for d in v:
        d = d.rstrip("/")
        if not _DIR.fullmatch(d) or any(part in (".", "..") for part in d.split("/")):
            raise MaestroError(f"[context] extra_dirs: {d!r} is not a plain relative directory", code="invalid_config")
        if any(d == f or d.startswith(f + "/") or f.startswith(d + "/") for f in (*CONTEXT_DIRS, *MEMORY_DIRS, *out)):
            raise MaestroError(f"[context] extra_dirs: {d!r} overlaps another context directory", code="invalid_config")
        out.append(d)
    return out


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


def _entries(root: Path, sha: str, directory: str, extra: bool = False) -> list[dict]:
    """The `.md` blobs directly in `directory` at `sha`; for an `extra` directory, also in its subfolders,
    and only regular files (a committed link is not a document)."""
    out = git(root, "ls-tree", *(["-r"] if extra else []), "-z", sha, "--", f"{directory}/")
    items = []
    for rec in filter(None, out.split("\0")):
        meta, path = rec.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or not path.endswith(".md") or (extra and mode not in ("100644", "100755")):
            continue
        data = git(root, "cat-file", "blob", oid, text=False)
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise MaestroError(f"{path} at {sha} is not valid UTF-8", code="context_error") from None
        items.append({"id": Path(path).stem, "path": path, "sha256": sha256(data), "content": content})
    return sorted(items, key=lambda i: i["path"])


def _commit_times(root: Path, sha: str, dirs=CONTEXT_DIRS) -> dict[str, int]:
    """{path: committer time of the newest first-parent commit up to `sha` that changed it}: a document that
    came in through a merge counts from the merge."""
    out, when = {}, 0
    for token in git(root, "log", "-z", "--first-parent", "--diff-merges=first-parent", "--format=%x01%ct",
                     "--name-only", "--no-renames", sha, "--",
                     *dirs).split("\0"):
        token = token.lstrip("\n")
        if token.startswith("\x01"):
            when = int(token[1:])
        elif token:
            out[token] = max(when, out.get(token, 0))
    return out


def build_context(root: Path, base_sha: str, run_id: str, version: int, topic: str | None, extra=()) -> dict:
    # every decision/handoff (and document of `extra` dirs) at base_sha; packets.py chooses per packet which
    # of them the task needs. Without `extra` there is no "documents" key: the bundle is as before.
    times = _commit_times(root, base_sha, (*CONTEXT_DIRS, *extra))
    decisions, handoffs, *documents = ([{**e, "committed_at": times.get(e["path"], 0)}
                                        for e in _entries(root, base_sha, d, d in extra)]
                                       for d in (*CONTEXT_DIRS, *extra))
    return {
        "schema_version": 1,
        "run_id": run_id,
        "context_version": version,
        "base_sha": base_sha,
        "topic": topic,
        "decisions": decisions,
        "handoffs": handoffs,
        **({"documents": [e for d in documents for e in d]} if extra else {}),
    }
