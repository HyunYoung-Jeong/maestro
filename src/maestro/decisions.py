"""Project decisions (§3.1): IDs issued once, and the decision-only commit to a local branch.

Two cases, chosen by `git worktree list --porcelain`:
  (a) branch not checked out: temporary index + conditional `update-ref <ref> <new> <expected>`;
  (b) branch checked out: guarded `add --intent-to-add` + `commit --only` in that worktree.
A checked-out branch's ref is never moved directly. Failed preconditions or hook rejections give
`decision_pending` with the ref unchanged; retries with the same ID converge to one commit.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import uuid
from datetime import date as _date
from pathlib import Path

from . import MaestroError
from .artifacts import sha256
from .store import now
from .workspace import worktrees

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
  decision_id TEXT PRIMARY KEY,
  run_id TEXT,
  branch TEXT NOT NULL,
  content TEXT NOT NULL,
  content_sha256 TEXT NOT NULL,
  supersedes TEXT,
  status TEXT NOT NULL,          -- issued | decision_pending | committed
  reason TEXT,
  commit_sha TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_request ON decisions (run_id, branch, content_sha256);
"""

ID_RE = re.compile(r"D-\d{8}-[0-9a-f]{32}")
DECISIONS_DIR = "docs/decisions"
_SUPERSEDES = re.compile(r"^- supersedes: (D-\d{8}-[0-9a-f]{32})$", re.M)


def new_decision_id(day: _date | None = None) -> str:
    return f"D-{(day or _date.today()):%Y%m%d}-{uuid.uuid4().hex}"


def _check_id(decision_id: str) -> str:
    if not ID_RE.fullmatch(decision_id or ""):
        raise MaestroError(f"invalid decision id {decision_id!r} (expected D-YYYYMMDD-<uuid4 hex>)",
                           code="invalid_decision_id")
    return decision_id


def render(decision_id: str, scope: str, decision: str, reason: str, evidence: str,
           status: str = "active", supersedes: str | None = None) -> str:
    """The decision document: ID (date + UUID), scope (task ID or `global`), decision and reason,
    evidence of confirmation, status, and the ID it replaces."""
    head = [f"# {decision_id}", "", f"- scope: {scope}", f"- status: {status}"]
    if supersedes:
        head.append(f"- supersedes: {_check_id(supersedes)}")
    return "\n".join(head + ["", "## Decision", decision.strip(), "", "## Reason", reason.strip(),
                             "", "## Evidence", evidence.strip(), ""])


def supersedes_of(content: str) -> str | None:
    m = _SUPERSEDES.search(content)
    return m.group(1) if m else None


# --- the record (SQLite) -----------------------------------------------------------------------

def record(conn, branch: str, content: str, run_id: str | None = None,
           decision_id: str | None = None, day: _date | None = None) -> str:
    """Issue an ID once and reuse it. Without decision_id, a retry of the same request
    (run, branch, content) gets the same ID. An existing ID with different content is refused."""
    digest = sha256(content.encode("utf-8"))
    if decision_id is None:
        row = conn.execute("SELECT decision_id FROM decisions WHERE run_id IS ? AND branch=? "
                           "AND content_sha256=?", (run_id, branch, digest)).fetchone()
        if row:
            return row[0]
        decision_id = new_decision_id(day)
    _check_id(decision_id)
    row = conn.execute("SELECT content_sha256, branch FROM decisions WHERE decision_id=?",
                       (decision_id,)).fetchone()
    if row:
        if (row[0], row[1]) != (digest, branch):
            raise MaestroError(f"{decision_id} already exists with different content or branch",
                               code="decision_conflict", decision_id=decision_id)
        return decision_id
    conn.execute("INSERT INTO decisions (decision_id, run_id, branch, content, content_sha256, "
                 "supersedes, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (decision_id, run_id, branch, content, digest, supersedes_of(content), "issued",
                  now(), now()))
    return decision_id


def mark(conn, decision_id: str, result: dict) -> None:
    """Store a commit_decision() outcome (committed / decision_pending + reason)."""
    status = "committed" if result["status"] in ("committed", "already_committed") else result["status"]
    conn.execute("UPDATE decisions SET status=?, reason=?, commit_sha=?, updated_at=? WHERE decision_id=?",
                 (status, result.get("reason"), result.get("commit_sha"), now(), decision_id))


def get(conn, decision_id: str):
    return conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()


# --- the commit (Git) --------------------------------------------------------------------------

def _git(cwd: Path, *args: str, env: dict | None = None, input: bytes | None = None):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, input=input,
                          env={**os.environ, **env} if env else None)


def _out(proc) -> str:
    if proc.returncode != 0:
        raise MaestroError(f"git failed: {proc.stderr.decode(errors='replace').strip()}", code="git_error")
    return proc.stdout.decode().strip()


def _pending(reason: str, **extra) -> dict:
    return {"status": "decision_pending", "reason": reason, **extra}


def _blob_at(repo: Path, rev: str, path: str) -> bytes | None:
    proc = _git(repo, "cat-file", "blob", f"{rev}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def _tip_check(repo: Path, tip: str, decision_id: str, rel: str, data: bytes) -> dict | None:
    """Re-check against the branch tip: already committed? ID clash? supersedes still valid?"""
    existing = _blob_at(repo, tip, rel)
    if existing == data:
        return {"status": "already_committed", "commit_sha": tip}
    if existing is not None:
        raise MaestroError(f"{rel} already exists at {tip} with different content",
                           code="decision_conflict", decision_id=decision_id)
    target = supersedes_of(data.decode("utf-8"))
    if target is None:
        return None
    if _blob_at(repo, tip, f"{DECISIONS_DIR}/{target}.md") is None:
        return _pending("superseded_decision_missing", superseded=target)
    names = _out(_git(repo, "ls-tree", "-z", "--name-only", tip, "--", f"{DECISIONS_DIR}/")).split("\0")
    for name in filter(None, names):
        other = _blob_at(repo, tip, name)
        if other is not None and supersedes_of(other.decode("utf-8", "replace")) == target:
            return _pending("superseded_by_other_decision", superseded=target, other=name)
    return None


def _holds(wt: dict, ref: str) -> bool:
    """The worktree has `ref` checked out, including mid-rebase (HEAD detached, branch still busy)."""
    if wt.get("branch") == ref:
        return True
    if "detached" not in wt or "prunable" in wt:
        return False
    for marker in ("rebase-merge/head-name", "rebase-apply/head-name"):
        proc = _git(Path(wt["worktree"]), "rev-parse", "--git-path", marker)
        name = Path(wt["worktree"], proc.stdout.decode().strip())
        if proc.returncode == 0 and name.is_file() and name.read_text().strip() == ref:
            return True
    return False


def commit_decision(repo: Path, branch: str, decision_id: str, content: str,
                    expected_tip: str | None = None) -> dict:
    """Add one commit holding only docs/decisions/<id>.md to local `branch`.
    Returns {status: committed|already_committed|decision_pending, commit_sha?, reason?, mode}."""
    _check_id(decision_id)
    ref = f"refs/heads/{branch}"
    if _git(repo, "check-ref-format", ref).returncode != 0:
        raise MaestroError(f"invalid branch {branch!r}", code="invalid_branch")
    tip = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if tip.returncode != 0:
        raise MaestroError(f"branch {branch!r} does not exist", code="unknown_branch")
    rel, data = f"{DECISIONS_DIR}/{decision_id}.md", content.encode("utf-8")
    checked_out = [w for w in worktrees(repo) if _holds(w, ref)]
    if checked_out:
        return {**_commit_in_worktree(Path(checked_out[0]["worktree"]), ref, decision_id, rel, data,
                                      expected_tip), "mode": "worktree"}
    return {**_commit_unchecked(repo, ref, decision_id, rel, data,
                                expected_tip or tip.stdout.decode().strip()), "mode": "update-ref"}


def _commit_unchecked(repo, ref, decision_id, rel, data, expected) -> dict:
    msg = f"decision: {decision_id}"
    for attempt in range(2):  # one retry after the tip moved (§3.1)
        if attempt:
            expected = _out(_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}"))
        done = _tip_check(repo, expected, decision_id, rel, data)
        if done:
            return done
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            _out(_git(repo, "read-tree", expected, env=env))
            blob = _out(_git(repo, "hash-object", "-w", "--stdin", input=data))
            _out(_git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", env=env))
            tree = _out(_git(repo, "write-tree", env=env))
        commit = _git(repo, "commit-tree", tree, "-p", expected, "-m", msg)
        if commit.returncode != 0:
            return _pending("commit_failed", detail=commit.stderr.decode(errors="replace").strip())
        new = commit.stdout.decode().strip()
        if _git(repo, "update-ref", "-m", msg, ref, new, expected).returncode == 0:
            return {"status": "committed", "commit_sha": new}
    return _pending("tip_moved")


def _commit_in_worktree(wt: Path, ref, decision_id, rel, data, expected) -> dict:
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        if Path(wt, _out(_git(wt, "rev-parse", "--git-path", marker))).exists():
            return _pending("operation_in_progress", operation=marker, worktree=str(wt))
    head = _out(_git(wt, "rev-parse", "--verify", "HEAD"))
    if expected and head != expected:
        return _pending("head_moved", head=head, expected=expected)
    done = _tip_check(wt, head, decision_id, rel, data)
    if done:
        if _out(_git(wt, "status", "--porcelain", "-z", "--", rel)):
            return _pending("decision_file_modified_in_worktree", worktree=str(wt))
        return done
    if _out(_git(wt, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching",
                 "--", f"{DECISIONS_DIR}/")):
        return _pending("uncommitted_changes_in_decisions", worktree=str(wt))
    path = wt / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as f:  # status above proved it absent
        f.write(data)
    msg = f"decision: {decision_id}"
    proc = _git(wt, "add", "--intent-to-add", "--", rel)
    if proc.returncode == 0:
        proc = _git(wt, "commit", "--only", "-q", "-m", msg, "--", rel)
    if proc.returncode != 0:
        # Undo only what this attempt made, and only if it is still exactly ours.
        if path.exists() and path.read_bytes() == data:
            _git(wt, "rm", "--cached", "-q", "--ignore-unmatch", "--", rel)
            path.unlink()
        return _pending("commit_rejected", detail=proc.stderr.decode(errors="replace").strip())
    new = _out(_git(wt, "rev-parse", "--verify", "HEAD"))
    # Success only once the tip holds the file and the worktree shows no change for it.
    if _blob_at(wt, new, rel) != data or _out(_git(wt, "status", "--porcelain", "-z", "--", rel)):
        return _pending("verify_failed", commit_sha=new)
    return {"status": "committed", "commit_sha": new}
