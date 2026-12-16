"""Per-task git worktrees, write-scope checks from actual Git changes, and candidate freezing.

Every path list comes from Git itself (`-z` output, `--` before pathspecs), never from a worker's
claim. File names are data: spaces, unicode and leading dashes pass through untouched.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import MaestroError
from .artifacts import canonical_json, pretty_json, sha256, write_once
from .context import git
from .spec import norm_path

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # SHA-1 and SHA-256 repositories
GITLINK = "160000"


def _check_id(kind: str, value: str) -> str:
    if not _ID.fullmatch(value) or value.endswith((".", ".lock")) or ".." in value:
        raise MaestroError(f"invalid {kind} {value!r}", code="invalid_id", kind=kind)
    return value


def _covers(path: str, owned_paths, form) -> bool:
    path = form(path)
    return any(path == o or (o.endswith("/") and path.startswith(o)) for o in map(form, owned_paths))


def in_scope(path: str, owned_paths) -> bool:
    """`path` is a changed file (as git reports it). Owned entries are files or directories ending
    in '/'. Same boundary as spec._overlap: `tests/` covers `tests/x`, never `tests_old/x`. Exact
    match only: neither Unicode normalisation nor case folding widens what a task may write."""
    return _covers(path, owned_paths, str)


def case_collision(path: str, owned_paths) -> bool:
    """`path` is not in scope but matches an owned entry once normalised (NFC) or case-folded (on
    such a filesystem it would overwrite the owned file): reported on the violation, never allowed."""
    return not in_scope(path, owned_paths) and _covers(path, owned_paths, norm_path)


# --- worktrees ---------------------------------------------------------------------------------

def worktrees(repo: Path) -> list[dict]:
    """`git worktree list --porcelain -z` as dicts: {worktree, HEAD, branch?, detached?, ...}."""
    out, items, cur = git(repo, "worktree", "list", "--porcelain", "-z"), [], {}
    for field in out.split("\0"):
        if not field:
            if cur:
                items.append(cur)
            cur = {}
            continue
        key, _, value = field.partition(" ")
        cur[key] = value if value else True
    return items


def create_worktree(repo: Path, run_id: str, task_id: str, base_sha: str) -> dict:
    """Create (or return the matching existing) worktree `.maestro/worktrees/<run>/<task>` on
    branch `maestro/<run>/<task>` starting at base_sha. A different base or branch is an error."""
    _check_id("run id", run_id), _check_id("task id", task_id)
    base_sha = git(repo, "rev-parse", "--verify", "--end-of-options", f"{base_sha}^{{commit}}").strip()
    branch = f"maestro/{run_id}/{task_id}"
    path = repo / ".maestro" / "worktrees" / run_id / task_id
    info = {"run_id": run_id, "task_id": task_id, "base_sha": base_sha, "branch": branch}
    # The sidecar pins the base: a branch that already advanced can't tell us its start point.
    sidecar = path.parent / f"{task_id}.json"
    try:
        write_once(sidecar, pretty_json(info))
    except MaestroError:
        raise MaestroError(f"worktree for {run_id}/{task_id} exists with a different base or branch",
                           code="worktree_mismatch", path=str(path)) from None
    for wt in worktrees(repo):
        if Path(wt["worktree"]).resolve() == path.resolve():
            if wt.get("branch") != f"refs/heads/{branch}":
                raise MaestroError(f"{path} is checked out on {wt.get('branch') or 'a detached HEAD'}",
                                   code="worktree_mismatch", path=str(path))
            return {**info, "path": str(path)}
    git(repo, "worktree", "prune")  # a worktree dir deleted by hand keeps its branch checked out otherwise
    tip = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"],
                         capture_output=True, text=True).stdout.strip()
    if not tip:
        git(repo, "worktree", "add", "-q", "-b", branch, "--", str(path), base_sha)
    elif subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", base_sha, tip]).returncode == 0:
        git(repo, "worktree", "add", "-q", "--", str(path), branch)  # recreated on its branch: the work stays
    else:
        raise MaestroError(f"branch {branch} exists but does not start at {base_sha}", code="worktree_mismatch",
                           path=str(path), branch_tip=tip)
    return {**info, "path": str(path)}


def remove_worktree(repo: Path, run_id: str, task_id: str, delete_branch: bool = False) -> None:
    """Remove the task worktree (refuses if it has uncommitted changes) and its sidecar."""
    path = repo / ".maestro" / "worktrees" / run_id / task_id
    if path.exists():
        git(repo, "worktree", "remove", "--", str(path))
    (path.parent / f"{task_id}.json").unlink(missing_ok=True)
    if delete_branch:
        git(repo, "branch", "-D", "--", f"maestro/{run_id}/{task_id}")


# --- changes and scope -------------------------------------------------------------------------

def _diff_changes(repo: Path, base: str, cand: str) -> list[dict]:
    """Committed changes base..cand from `git diff --raw -z` (modes included). Both must be full
    SHAs (never parsed as options); submodule ignore settings are overridden, and a gitlink change
    is marked so scope checks refuse it."""
    if not (_SHA.fullmatch(base) and _SHA.fullmatch(cand)):
        raise MaestroError(f"diff needs two resolved commit SHAs, not {base!r}..{cand!r}", code="invalid_input")
    fields = git(repo, "diff", "--raw", "-z", "-M", "--no-ext-diff", "--no-abbrev", "--ignore-submodules=none",
                 base, cand, "--").split("\0")
    changes, i = [], 0
    while i < len(fields) and fields[i]:
        old_mode, new_mode, *_rest, status = fields[i].lstrip(":").split(" ")
        extra = {"gitlink": True} if GITLINK in (old_mode, new_mode) else {}
        if status[0] in "RC":  # rename/copy: both sides are checked
            changes += [{"path": fields[i + 1], "kind": f"{status[0]}-from", "source": "committed", **extra},
                        {"path": fields[i + 2], "kind": f"{status[0]}-to", "source": "committed", **extra}]
            i += 3
        else:
            changes.append({"path": fields[i + 1], "kind": status[0], "source": "committed", **extra})
            i += 2
    return changes


def uncommitted(worktree: Path) -> list[dict]:
    """Staged, unstaged and untracked (not ignored) changes, from `git status -z`."""
    fields = git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                 "--ignore-submodules=none").split("\0")
    changes, i = [], 0
    while i < len(fields) and fields[i]:
        xy, path = fields[i][:2], fields[i][3:]
        i += 1
        if xy == "??":
            changes.append({"path": path, "kind": "A", "source": "untracked"})
            continue
        if "R" in xy or "C" in xy:  # `XY new\0old\0`
            changes.append({"path": fields[i], "kind": "R-from", "source": "staged"})
            i += 1
        if xy[0] not in " ?":
            changes.append({"path": path, "kind": xy[0], "source": "staged"})
        if xy[1] not in " ?":
            changes.append({"path": path, "kind": xy[1], "source": "unstaged"})
    return changes


def scope_check(repo: Path, task_id: str, base_sha: str, owned_paths, *,
                worktree: Path | None = None, candidate_ref: str | None = None) -> dict:
    """Actual Git changes from base_sha to the candidate (a ref, or a worktree's HEAD plus its
    uncommitted/untracked files), checked against owned_paths. Only this task's changes count."""
    if (worktree is None) == (candidate_ref is None):
        raise MaestroError("give exactly one of worktree or candidate_ref", code="invalid_input")
    where = worktree if worktree is not None else repo
    cand = git(where, "rev-parse", "--verify", "--end-of-options",
               f"{candidate_ref or 'HEAD'}^{{commit}}").strip()
    base_sha = git(where, "rev-parse", "--verify", "--end-of-options", f"{base_sha}^{{commit}}").strip()
    changes = _diff_changes(where, base_sha, cand)
    pending = uncommitted(worktree) if worktree is not None else []
    owned = sorted(owned_paths)
    # a gitlink (submodule) change is never in scope until an ADR allows submodules
    violations = [{"task_id": task_id, "owned_paths": owned, **c,
                   **({"case_collision": True} if case_collision(c["path"], owned) else {})}
                  for c in changes + pending if c.get("gitlink") or not in_scope(c["path"], owned)]
    return {"task_id": task_id, "base_sha": base_sha, "candidate_sha": cand, "owned_paths": owned,
            "changes": changes, "uncommitted": pending, "violations": violations,
            "ok": not violations and not pending}


# --- candidate freeze --------------------------------------------------------------------------

def candidate_id(candidate_sha: str, artifact_list: list[dict]) -> str:
    """sha256 over the final SHA and the canonical frozen artifact list (id, location, hash)."""
    items = sorted(({k: a[k] for k in ("id", "path", "sha256")} for a in artifact_list),
                   key=lambda a: a["id"])
    return sha256(canonical_json({"candidate_sha": candidate_sha, "artifacts": items}))


def freeze_candidate(repo: Path, run_dir: Path, run_id: str, task_id: str, base_sha: str,
                     worktree: Path, owned_paths, artifacts: dict[str, Path] | None = None, *,
                     plan_version: int | None = None) -> dict:
    """`flow ready` core. Requires a clean, in-scope worktree. Writes (write-once)
    `tasks/<task>/candidates/[v<plan_version>/]<candidate_id>/{candidate.json,change.diff}` under
    run_dir (keyed by plan version: the same commit under a later plan may own other paths) and
    returns {"candidate": doc, "files": {run-relative path: sha256}, "path": run-relative dir}. Same inputs -> same files."""
    _check_id("task id", task_id)
    check = scope_check(repo, task_id, base_sha, owned_paths, worktree=worktree)
    if not check["ok"]:
        raise MaestroError(f"task {task_id} is not ready: out-of-scope or uncommitted changes",
                           code="candidate_not_ready", violations=check["violations"],
                           uncommitted=check["uncommitted"])
    arts = []
    for art_id, p in sorted((artifacts or {}).items()):
        p = Path(p)
        if not p.is_file():
            raise MaestroError(f"artifact {art_id!r} not found at {p}", code="missing_artifact")
        arts.append({"id": art_id, "path": str(p), "sha256": sha256(p.read_bytes())})
    cand = check["candidate_sha"]
    diff = git(worktree, "diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
               "--ignore-submodules=none", "-M", check["base_sha"], cand, "--", text=False)
    cid = candidate_id(cand, arts)
    doc = {"schema_version": 1, "run_id": run_id, "task_id": task_id, "base_sha": check["base_sha"],
           "candidate_sha": cand, "candidate_id": cid, "owned_paths": check["owned_paths"],
           "changes": check["changes"], "artifacts": arts, "diff_sha256": sha256(diff)}
    rel = f"tasks/{task_id}/candidates/" + (f"v{plan_version}/" if plan_version is not None else "") + cid
    files = {}
    for name, data in (("change.diff", diff), ("candidate.json", pretty_json(doc))):
        files[f"{rel}/{name}"], _ = write_once(run_dir / rel / name, data)
    return {"candidate": doc, "files": files, "path": rel}
