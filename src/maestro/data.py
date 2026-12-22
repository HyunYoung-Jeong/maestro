"""Data registry (ADR-0025): which input data a check reads, by hash, and how sensitive it is.

`orchestration/data.toml` (optional):

    [data.<id>]                          # id: [a-z][a-z0-9_]{0,31}
    path = "/abs/path" | "rel/to/project" # a file or a directory (links inside a directory are refused)
    sha256 = "<64 hex>"                  # `./dev/flow data --hash PATH` prints it
    sensitivity = "public" | "private"

    [checks.<id>]  data = ["<id>", ...]  # in config.toml: the data this check reads

`submit` freezes the entries the plan's checks use as `data-vN.json`, after checking that each one still has
its registered hash (and that private data is not tracked by git). Before a check runs, the runtime checks
the hashes again (`not_run`, reason `data_changed`, if one moved) and passes each path as
`MAESTRO_DATA_<ID>`; after it, a changed hash fails the check (`data_modified`). A check that read private
data never has its log shown to a model; only its metrics.json reaches a packet.

Digest: a file's sha256; a directory's sha256 over the canonical JSON list of [relative path, sha256] of
its regular files, sorted. Hashes are cached in `.maestro/data-hash-cache.json` by (path, device, inode,
size, mtime_ns, ctime_ns); ctime moves on any change and no tool can set it back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

from . import MaestroError, store
from .artifacts import canonical_json

FILE = Path("orchestration/data.toml")
CACHE = Path(".maestro/data-hash-cache.json")
ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
HEX = re.compile(r"[0-9a-f]{64}")
SENSITIVITY = ("public", "private")


def _bad(msg: str, code: str = "invalid_data_registry", **details):
    raise MaestroError(f"data registry: {msg}", code=code, **details)


def load(root: Path) -> dict:
    """{id: {path, sha256, sensitivity}} from orchestration/data.toml; {} without the file."""
    p = root / FILE
    if not p.is_file():
        return {}
    try:
        doc = tomllib.loads(p.read_text("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        _bad(f"{FILE}: {e}")
    except OSError as e:
        _bad(f"{FILE} cannot be read: {type(e).__name__}")
    if set(doc) - {"data"} or not isinstance(doc.get("data", {}), dict):
        _bad(f"{FILE} holds only [data.<id>] tables")
    out = {}
    for did, e in doc.get("data", {}).items():
        if not ID.fullmatch(did):
            _bad(f"id {did!r} must match {ID.pattern}")
        if not isinstance(e, dict) or set(e) != {"path", "sha256", "sensitivity"}:
            _bad(f"[data.{did}] needs exactly path, sha256 and sensitivity")
        if not isinstance(e["path"], str) or not e["path"] or "\0" in e["path"]:
            _bad(f"[data.{did}] path must be a non-empty string")
        if not isinstance(e["sha256"], str) or not HEX.fullmatch(e["sha256"]):
            _bad(f"[data.{did}] sha256 must be 64 lowercase hex characters")
        if e["sensitivity"] not in SENSITIVITY:
            _bad(f"[data.{did}] sensitivity must be one of {list(SENSITIVITY)}")
        out[did] = {"path": str(resolve(root, e["path"])), "sha256": e["sha256"], "sensitivity": e["sensitivity"]}
    real = {i: os.path.realpath(e["path"]) for i, e in out.items()}
    for a in out:  # a public entry must not reach private data through an overlapping path (or the reverse)
        for b in out:
            if out[a]["sensitivity"] != out[b]["sensitivity"] and (
                    real[a] == real[b] or real[b].startswith(real[a].rstrip(os.sep) + os.sep)):
                _bad(f"[data.{a}] and [data.{b}] overlap but differ in sensitivity; register the private part "
                     "only as private")
    return out


def resolve(root: Path, path: str) -> Path:
    """An absolute path as it is; a relative one under the project root (normalised, `..` allowed out)."""
    return Path(os.path.normpath(Path(path) if os.path.isabs(path) else root / path))


def env_name(did: str) -> str:
    return f"MAESTRO_DATA_{did.upper()}"


def _file_sha(p: Path, cache: dict, read: bool = True) -> str | None:
    """The file's sha256, streamed, or the cached one if its metadata is unchanged; with `read` False a miss
    is None (the caller holds a lock it must not hold while reading)."""
    st = p.stat()
    key = os.path.realpath(p)
    meta = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    hit = cache.get(key)
    if isinstance(hit, list) and len(hit) == 6 and hit[:5] == meta and isinstance(hit[5], str) and HEX.fullmatch(hit[5]):
        return hit[5]  # anything else (an old or damaged entry) is a miss: it only costs time
    if not read:
        return None
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    cache[key] = [*meta, h.hexdigest()]
    return cache[key][5]


def digest(path: Path, cache: dict | None = None) -> str:
    """The registry digest of a file or directory (see the module doc). Raises data_unreadable."""
    cache = {} if cache is None else cache
    try:
        if path.is_file():
            return _file_sha(path, cache)
        if not path.is_dir():
            _bad(f"{path} is neither a file nor a directory", code="data_unreadable", path=str(path))
        items = []

        def fail(e):
            raise e
        for dirpath, dirnames, names in os.walk(path, onerror=fail):
            for n in dirnames + names:
                q = Path(dirpath) / n
                if q.is_symlink():
                    _bad(f"{q} is a link; a registered directory may hold only files and folders",
                         code="data_unreadable", path=str(q))
            for n in names:
                q = Path(dirpath) / n
                if not q.is_file():
                    _bad(f"{q} is not a regular file", code="data_unreadable", path=str(q))
                items.append([q.relative_to(path).as_posix(), _file_sha(q, cache)])
        return hashlib.sha256(canonical_json(sorted(items))).hexdigest()
    except OSError as e:
        _bad(f"{path} cannot be read: {type(e).__name__}", code="data_unreadable", path=str(path))


def current(root: Path, entry: dict) -> str:
    """digest() of a registry entry, with the project's hash cache."""
    cp = root / CACHE
    try:
        cache = json.loads(cp.read_text("utf-8")) if cp.is_file() else {}
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    out = digest(Path(entry["path"]), cache)
    tmp = cp.with_suffix(f".{os.getpid()}.tmp")
    try:
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cache), "utf-8")
        os.replace(tmp, cp)
    except OSError:
        pass  # a cache that cannot be written only costs time
    return out


def used_ids(entry: dict) -> list[str]:
    ids = entry.get("data", [])
    if not isinstance(ids, list) or not all(isinstance(i, str) and ID.fullmatch(i) for i in ids):
        raise MaestroError("[checks.<id>] data must be a list of data ids", code="invalid_config")
    return ids


def snapshot(root: Path, plan: dict, checks_cfg: dict, base_sha: str | None = None) -> dict | None:
    """The frozen `data-vN.json` for the plan's checks, or None if no check uses data (nothing is written).
    Refuses an unknown id, a hash that does not match, and private data that git tracks (now, or in the
    run's base commit, which the lead worktrees start from)."""
    want = sorted({i for c in plan["integration"]["checks"] for i in used_ids(
        checks_cfg.get(c) if isinstance(checks_cfg.get(c), dict) else {})})
    if not want:
        return None
    reg = load(root)
    if missing := [i for i in want if i not in reg]:
        _bad(f"checks use data ids not in {FILE}: {missing}", code="invalid_plan", missing=missing)
    for i in want:
        e = reg[i]
        if (got := current(root, e)) != e["sha256"]:
            _bad(f"{i}: {e['path']} has sha256 {got}, not the registered {e['sha256']}", code="data_changed",
                 data_id=i)
        if e["sensitivity"] == "private" and _tracked(root, Path(e["path"]), base_sha):
            _bad(f"{i}: private data at {e['path']} is tracked by git; keep it out of the repository",
                 code="data_tracked", data_id=i)
    return {"schema_version": 1, "run_id": plan["run_id"], "plan_version": plan["plan_version"],
            "data": {i: reg[i] for i in want}}


def _git_files(root: Path, *args: str) -> list[str]:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if p.returncode != 0:  # fail closed: private data is accepted only when git says it is not tracked
        _bad(f"git {args[0]} failed; cannot tell whether private data is tracked", code="data_tracked")
    return [f.decode("utf-8", "surrogateescape") for f in p.stdout.split(b"\0") if f]


def project_rel(root: Path, path: str | Path) -> list[str]:
    """Every project-relative spelling of `path` (as declared and with links resolved, against the root as
    given and resolved); [] when it is outside the project."""
    out = set()
    for p in {os.path.normpath(path), os.path.realpath(path)}:
        for r in {os.path.normpath(root), os.path.realpath(root)}:
            rel = os.path.relpath(p, r)
            if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
                out.add(Path(rel).as_posix())
    return sorted(out)


def _tracked(root: Path, path: Path, base_sha: str | None = None) -> bool:
    """`path` (or a file under it) is in the index or in `base_sha`, compared case-blind: on a
    case-insensitive volume another spelling is the same file."""
    rels = [r.casefold() for r in project_rel(root, path)]
    if not rels:
        return False
    files = _git_files(root, "ls-files", "-z")
    if base_sha:
        files += _git_files(root, "ls-tree", "-r", "-z", "--name-only", base_sha)
    return any(f.casefold() == r or r == "." or f.casefold().startswith(r + "/") for f in files for r in rels)


def frozen(root: Path, run_id: str, plan_version: int) -> dict:
    """The frozen registry of a plan version ({} if none was frozen), read against its recorded hash."""
    rel = f"data-v{plan_version}.json"
    conn = store.connect_readonly(root / ".maestro")
    try:
        if store.artifact_sha(conn, run_id, rel) is None:
            return {}
        data = store.read_frozen(conn, run_id, root / ".maestro" / "runs" / run_id, rel)
    finally:
        conn.close()
    if data is None:
        raise MaestroError(f"{rel} is missing or does not match its recorded hash", code="artifact_missing", path=rel)
    return json.loads(data)["data"]
