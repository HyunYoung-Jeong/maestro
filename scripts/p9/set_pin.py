#!/usr/bin/env python3
"""Set the [runtime] pin of a Maestro project (or the maestro-template repo).

    python3 scripts/p9/set_pin.py PROJECT --rev <40-hex SHA> [--version V] [--git URL]

PROJECT is a project root or its orchestration/config.toml. Without --version, the version is read
from pyproject.toml at that rev in this maestro checkout (`git show <rev>:pyproject.toml`), so the
rev must exist here. Only the keys inside the [runtime] table are rewritten; other text is kept.
"""

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

MAESTRO = Path(__file__).resolve().parents[2]


def version_at(rev: str, repo: Path = MAESTRO) -> str:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:pyproject.toml"], capture_output=True, text=True)
    if p.returncode != 0:
        sys.exit(f"set_pin: {rev} is not a commit of {repo}: {p.stderr.strip()} (pass --version)")
    return tomllib.loads(p.stdout)["project"]["version"]


def set_pin(config: Path, **values: str) -> None:
    text = config.read_text("utf-8")
    m = re.search(r"^\[runtime\][^\n]*\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    if not m:
        sys.exit(f"set_pin: {config} has no [runtime] table")
    body = m[1]
    for key, value in values.items():
        body, n = re.subn(rf'^{key}\s*=\s*"[^"\n]*"', f'{key} = "{value}"', body, count=1, flags=re.M)
        if n != 1:
            sys.exit(f"set_pin: no `{key} = \"...\"` line in [runtime] of {config}")
    config.write_text(text[:m.start(1)] + body + text[m.end(1):], "utf-8")
    tomllib.loads(config.read_text("utf-8"))  # still valid TOML


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("project", type=Path)
    ap.add_argument("--rev", required=True)
    ap.add_argument("--version")
    ap.add_argument("--git")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", a.rev):
        sys.exit(f"set_pin: --rev must be a full 40-hex lowercase commit SHA, not {a.rev!r}")
    if a.git and re.search(r"://[^/@\s]+@", a.git):
        sys.exit("set_pin: --git must not contain credentials")
    config = a.project if a.project.suffix == ".toml" else a.project / "orchestration" / "config.toml"
    values = {"rev": a.rev, "version": a.version or version_at(a.rev)}
    if a.git:
        values["git"] = a.git
    set_pin(config, **values)
    print(f"{config}: " + ", ".join(f"{k} = {v}" for k, v in values.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
