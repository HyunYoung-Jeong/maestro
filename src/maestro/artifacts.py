"""Write-once run artifacts and hashing helpers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import MaestroError


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj) -> bytes:
    """Stable bytes for hashing (sorted keys, no whitespace, UTF-8)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def pretty_json(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def migrate(doc, kind: str, supported: int):
    """The one migration hook (ADR-0001 C3): there are no legacy readers, so any
    schema_version other than the supported one is rejected."""
    version = doc.get("schema_version") if isinstance(doc, dict) else None
    if version != supported or isinstance(version, bool):
        raise MaestroError(
            f"unsupported schema_version {version!r} for {kind} (supported: {supported})",
            code="unsupported_schema_version", kind=kind, found=version, supported=supported)
    return doc


def write_once(path: Path, data: bytes) -> tuple[str, bool]:
    """Atomically create `path` with `data`. Returns (sha256, created).

    Same bytes already present -> idempotent (created=False).
    Different bytes already present -> MaestroError; the file is never overwritten.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # atomic and exclusive: fails if path exists
            created = True
        except FileExistsError:
            if path.read_bytes() != data:
                raise MaestroError(
                    f"{path.name} already exists with different content; refusing to overwrite",
                    code="artifact_conflict", path=str(path))
            created = False
    finally:
        os.unlink(tmp)
    return sha256(data), created


def replace_file(path: Path, data: bytes) -> None:
    """Atomically create or replace `path`. Only for files the caller has not recorded yet
    (the SQLite artifact record, not the file, is authoritative)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
