"""Where the running runtime came from, and whether it matches the project's pin (P9, ADR-0010).

The origin is read from the installed distribution's PEP 610 `direct_url.json` (through
importlib.metadata) and from git in an editable checkout, never from an environment variable:
- `pin`: installed from `git+<url>@<sha>` (`vcs_info.commit_id`), as `./dev/bootstrap` does;
- `dev`: an editable install (`dir_info.editable`), as `./dev/bootstrap --dev PATH` does. It carries
  the checkout's HEAD SHA and whether it has uncommitted changes, and the display line
  `dev override: <path> @ <SHA>[, dirty]`;
- `unknown`: anything else (no metadata, a plain wheel).

The pin is the `[runtime]` table of `orchestration/config.toml`:
    git = "<url>"  rev = "<40-hex SHA>"  version = "<exact version>"  schemas = {brief = 2, plan = 3}
"""

from __future__ import annotations

import functools
import json
import re
import subprocess
import tomllib
from importlib import metadata
from importlib.resources import files
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import __version__

DIST = "maestro-runtime"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CRED_RE = re.compile(r"(://)[^/@\s]+@")


def redact(text: str) -> str:
    """`scheme://user:token@host` -> `scheme://***@host`, anywhere in the text."""
    return _CRED_RE.sub(r"\1***@", text)


def _git(path: Path, *args: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


@functools.cache  # the code of this process was loaded once; its origin does not change
def origin() -> dict:
    try:
        dist = metadata.distribution(DIST)
    except metadata.PackageNotFoundError:
        return {"source": "unknown", "version": __version__, "dev_override": None}
    raw = dist.read_text("direct_url.json")
    url = json.loads(raw) if raw else {}
    out = {"version": dist.version, "dev_override": None}
    vcs = url.get("vcs_info") or {}
    if vcs.get("vcs") == "git":
        return {"source": "pin", **out, "url": redact(url.get("url", "")), "commit": vcs.get("commit_id")}
    if (url.get("dir_info") or {}).get("editable") and url.get("url", "").startswith("file:"):
        path = unquote(urlsplit(url["url"]).path)
        head = _git(Path(path), "rev-parse", "HEAD")
        porcelain = _git(Path(path), "status", "--porcelain")
        sha = head.strip() if head else None
        dirty = None if porcelain is None else bool(porcelain.strip())
        line = f"dev override: {path} @ {sha or 'unknown'}" + (", dirty" if dirty else "")
        return {"source": "dev", **out, "path": path, "commit": sha, "dirty": dirty, "dev_override": line}
    return {"source": "unknown", **out}


def supported_schemas() -> dict[str, list[int]]:
    """Spec schema versions this runtime reads, from its bundled `<kind>-vN.schema.json` files."""
    out: dict[str, list[int]] = {}
    for f in files("maestro").joinpath("schemas").iterdir():
        m = re.fullmatch(r"(brief|plan)-v(\d+)\.schema\.json", f.name)
        if m:
            out.setdefault(m[1], []).append(int(m[2]))
    return {k: sorted(v) for k, v in sorted(out.items())}


def check_pin(root: Path, org: dict | None = None) -> dict:
    """Compare the running runtime with the project's `[runtime]` pin. `problems` lists each wrong
    pin/version/schema combination with what to do; an empty list means the pin is honoured."""
    org = org or origin()
    path = root / "orchestration" / "config.toml"
    try:
        pin = tomllib.loads(path.read_text("utf-8")).get("runtime") if path.is_file() else None
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as e:
        return {"status": "error", "problems": [f"config.toml: {e}"]}
    if not isinstance(pin, dict):
        return {"status": "no_pin", "problems": [], "note": "no [runtime] table in orchestration/config.toml"}
    shown = {k: (redact(v) if isinstance(v, str) else v) for k, v in pin.items()}
    problems = []
    rev, version, schemas = pin.get("rev"), pin.get("version"), pin.get("schemas")
    if not (isinstance(rev, str) and SHA_RE.match(rev)) or rev == "0" * 40:
        problems.append(f"pin rev {rev!r} is not a full 40-hex commit SHA (or is the placeholder)")
    if not isinstance(version, str) or not version:
        problems.append("pin version is missing")
    supported = supported_schemas()
    if not isinstance(schemas, dict) or not schemas:
        problems.append("pin schemas is missing (expected e.g. {brief = 2, plan = 3})")
    else:
        for kind, v in schemas.items():
            if v not in supported.get(kind, []):
                problems.append(f"schema {kind} v{v} is not supported by runtime {org.get('version')} "
                                f"(supported: {supported.get(kind, [])}); migrate the project's {kind} "
                                f"files or pin a runtime that reads v{v}")
    if org["source"] == "dev":  # an override is expected to differ from the pin; report, don't fail
        return {"status": "dev_override", "pin": shown, "problems": problems, "dev_override": org["dev_override"],
                "note": "results from a dev override are not release results; ./dev/bootstrap --release"}
    if org["source"] == "pin":
        if isinstance(version, str) and org["version"] != version:
            problems.append(f"installed version {org['version']} != pin version {version}: run ./dev/bootstrap")
        if isinstance(rev, str) and org.get("commit") != rev:
            problems.append(f"installed commit {org.get('commit')} != pin rev {rev}: run ./dev/bootstrap")
    else:
        problems.append("the runtime was not installed from the pin (no PEP 610 git origin): run ./dev/bootstrap")
    return {"status": "mismatch" if problems else "ok", "pin": shown, "problems": problems}
