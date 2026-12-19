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
import hashlib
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
SCHEMA_KINDS = ("brief", "plan")


# --- shared with maestro-template dev/bootstrap.py: keep these two functions identical ---------------
def redact(text):
    """Hide the userinfo, query and fragment of every URL-like token (`scheme://` up to whitespace).
    Each token is parsed with urlsplit, so quotes or extra @ inside the userinfo cannot end it early."""
    def one(m):
        token = m[0]
        try:
            u = urlsplit(token)
        except ValueError:
            return token.split("://", 1)[0] + "://***"
        netloc = "***@" + u.netloc.rpartition("@")[2] if "@" in u.netloc else u.netloc
        return (f"{u.scheme}://{netloc}{u.path}" + ("?***" if "?" in token[len(u.scheme) + 3:] else "")
                + ("#***" if "#" in token else ""))
    return re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", one, text)


def normalize_url(url):
    """A comparable repository URL. Always drop a `git+` prefix, the query, the fragment and one
    trailing slash. Only for http(s), where userinfo is a credential, drop the userinfo; and only for
    http(s) on github.com, gitlab.com or bitbucket.org, which serve `x` and `x.git` alike, drop a
    trailing `.git`. Everything else is compared exactly (ssh and scp-style users, file paths, .git)."""
    url = url.strip()
    url = re.split(r"[?#]", url[4:] if url.startswith("git+") else url, maxsplit=1)[0]
    url = url[:-1] if url.endswith("/") else url
    m = re.match(r"(https?)://(?:[^/]*@)?([^/]*)(.*)", url, re.I)
    if not m:
        return url
    host, path = m[2], m[3]
    if host.lower().split(":")[0] in ("github.com", "gitlab.com", "bitbucket.org") and path.endswith(".git"):
        path = path[:-4]
    return f"{m[1].lower()}://{host}{path}"
# --- end of shared functions ---------------------------------------------------------------------


def redact_value(value):
    """redact() applied to every string inside nested lists, tuples and dicts."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    if isinstance(value, dict):
        return {redact_value(k): redact_value(v) for k, v in value.items()}
    return value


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
        raw = url.get("url", "")  # displayed redacted; compared through a hash (ssh users are significant)
        return {"source": "pin", **out, "url": redact(raw), "commit": vcs.get("commit_id"),
                "url_sha256": hashlib.sha256(normalize_url(raw).encode()).hexdigest()}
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


def missing_extras(extras: list[str]) -> list[str]:
    """Each declared `[runtime] extras` name whose packages are not installed (F-17)."""
    if not extras:
        return []
    try:
        reqs = metadata.distribution("maestro-runtime").requires or []
    except metadata.PackageNotFoundError:
        return []
    out = []
    for extra in extras:
        names = [re.split(r"[\s;<>=!~\[]", r, maxsplit=1)[0] for r in reqs
                 if re.search(rf"extra\s*==\s*[\"']{re.escape(extra)}[\"']", r)]
        if not names:
            out.append(f"extra {extra!r} is not an extra of maestro-runtime")
            continue
        for name in names:
            try:
                metadata.distribution(name)
            except metadata.PackageNotFoundError:
                out.append(f"extra {extra!r} needs {name}, which is not installed: run ./dev/bootstrap")
    return out


def check_pin(root: Path, org: dict | None = None) -> dict:
    """Compare the running runtime with the project's `[runtime]` pin. `problems` lists each wrong
    pin/version/schema combination with what to do; an empty list means the pin is honoured.
    status: ok | mismatch | dev_override | invalid_pin (the declaration itself is wrong or
    incomplete) | no_pin | error. Every message is redacted."""
    org = org or origin()
    path = root / "orchestration" / "config.toml"
    try:
        pin = tomllib.loads(path.read_text("utf-8")).get("runtime") if path.is_file() else None
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as e:
        return {"status": "error", "problems": [redact(f"config.toml: {e}")]}
    if not isinstance(pin, dict):
        return {"status": "no_pin", "problems": [], "note": "no [runtime] table in orchestration/config.toml"}
    shown = redact_value(pin)
    invalid, problems = [], []
    git_url, rev, version, schemas = pin.get("git"), pin.get("rev"), pin.get("version"), pin.get("schemas")
    if not isinstance(git_url, str) or not git_url:
        invalid.append("pin git (the runtime repository URL) is missing")
    if not (isinstance(rev, str) and SHA_RE.match(rev)) or rev == "0" * 40:
        invalid.append(f"pin rev {rev!r} is not a full 40-hex commit SHA (or is the placeholder)")
    if not isinstance(version, str) or not version:
        invalid.append("pin version is missing")
    supported = supported_schemas()
    if not isinstance(schemas, dict):
        invalid.append("pin schemas is missing (expected {brief = 2, plan = 3})")
        schemas = {}
    for kind in SCHEMA_KINDS:  # same rule as dev/bootstrap: exactly brief and plan, integer versions
        if kind not in schemas:
            invalid.append(f"pin schemas is incomplete: {kind} is missing (expected {{brief = N, plan = N}})")
        elif type(schemas[kind]) is not int:
            invalid.append(f"pin schemas {kind} must be an integer version, not {schemas[kind]!r}")
    for kind in sorted(set(schemas) - set(SCHEMA_KINDS), key=str):
        invalid.append(f"pin schemas has an unknown kind {kind!r} (only {SCHEMA_KINDS})")
    for kind, v in schemas.items():
        if kind in SCHEMA_KINDS and type(v) is int and v not in supported.get(kind, []):
            problems.append(f"schema {kind} v{v} is not supported by runtime {org.get('version')} "
                            f"(supported: {supported.get(kind, [])}); migrate the project's {kind} "
                            f"files or pin a runtime that reads v{v}")
    if org["source"] == "pin":
        if isinstance(version, str) and org["version"] != version:
            problems.append(f"installed version {org['version']} != pin version {version}: run ./dev/bootstrap")
        if isinstance(rev, str) and org.get("commit") != rev:
            problems.append(f"installed commit {org.get('commit')} != pin rev {rev}: run ./dev/bootstrap")
        want = normalize_url(git_url) if isinstance(git_url, str) else None
        have = (org["url_sha256"] == hashlib.sha256(want.encode()).hexdigest() if "url_sha256" in org and want
                else normalize_url(org.get("url") or "") == want)
        if want is not None and not have:
            problems.append(f"installed from {org.get('url')}, not the pinned repository {git_url}: "
                            "run ./dev/bootstrap")
    elif org["source"] != "dev":
        problems.append("the runtime was not installed from the pin (no PEP 610 git origin): run ./dev/bootstrap")
    extras = pin.get("extras", [])
    if not isinstance(extras, list) or not all(isinstance(x, str) for x in extras):
        invalid.append(f"pin extras must be a list of extra names such as [\"slack\"], not {extras!r}")
    else:
        problems += missing_extras(extras)
    out = {"pin": shown, "problems": [redact(p) for p in invalid + problems]}
    if invalid:
        return {"status": "invalid_pin", **out}
    if org["source"] == "dev":  # an override is expected to differ from the pin; report, don't fail
        return {"status": "dev_override", **out, "dev_override": org["dev_override"],
                "note": "results from a dev override are not release results; ./dev/bootstrap --release"}
    return {"status": "mismatch" if problems else "ok", **out}
