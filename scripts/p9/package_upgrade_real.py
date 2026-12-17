#!/usr/bin/env python3
"""P9 package upgrade against the REAL runtime repository (network; no model calls).

    caffeinate -i python3 scripts/p9/package_upgrade_real.py --rev <pushed SHA> [--rev2 <older pushed SHA>]

Copies the maestro-template checkout (default ../maestro-template, or --template) into a temp
derived repo, pins it to --rev with scripts/p9/set_pin.py, then with the system python3:
  1. ./dev/bootstrap (pip builds from git+<template git URL>@rev, downloading setuptools and the
     dependencies from PyPI), ./dev/flow doctor (origin = pin, pin check ok), ./dev/flow demo --fake;
  2. with --rev2: upgrade/rollback rev -> rev2 -> rev, doctor after each;
  3. a repository that does not exist must be a permission error (exit 3), with no credentials shown.
Prints a JSON summary; exit 0 only if every step passed. The temp dir is kept for inspection.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAESTRO = HERE.parents[1]
MISSING = "https://github.com/HyunYoung-Jeong/maestro-p9-does-not-exist.git"


def sh(argv, cwd):
    p = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rev", required=True)
    ap.add_argument("--rev2")
    ap.add_argument("--template", type=Path, default=MAESTRO.parent / "maestro-template")
    a = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="maestro-p9-real-")) / "derived"
    shutil.copytree(a.template, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                ["git", "-c", "user.name=p9", "-c", "user.email=p9@example.invalid", "commit", "-q", "-m", "t"]):
        sh(cmd, root)
    steps, ok = [], True

    def step(name, passed, **info):
        nonlocal ok
        ok = ok and passed
        steps.append({"step": name, "passed": passed, "label": "real", **info})

    def pin_and_check(rev):
        code, out, err = sh([sys.executable, HERE / "set_pin.py", root, "--rev", rev], root)
        if code:
            step(f"set_pin {rev}", False, error=err.strip())
            return
        code, out, err = sh(["python3", root / "dev" / "bootstrap"], root)
        step(f"bootstrap {rev}", code == 0, exit=code, tail=err.strip().splitlines()[-3:])
        code, out, err = sh([root / "dev" / "flow", "doctor"], root)
        doc = json.loads(out) if out.strip().startswith("{") else {}
        org, pin = doc.get("runtime", {}), doc.get("runtime_pin", {})
        step(f"doctor {rev}", org.get("source") == "pin" and org.get("commit") == rev and pin.get("status") == "ok",
             runtime=org, runtime_pin=pin)

    pin_and_check(a.rev)
    code, out, err = sh([root / "dev" / "flow", "demo", "--fake"], root)
    step("demo --fake", code == 0, final_state=(json.loads(out) if out.strip().startswith("{") else {}).get(
        "final_state"), note="fake adapters; the install is real")
    if a.rev2:
        pin_and_check(a.rev2)
        pin_and_check(a.rev)
    cfg = root / "orchestration" / "config.toml"
    text = cfg.read_text()
    secret_url = MISSING.replace("https://", "https://p9-canary:not-a-real-token@")
    cfg.write_text("\n".join(f'git = "{secret_url}"' if line.startswith("git = ") else line
                             for line in text.splitlines()) + "\n")
    code, out, err = sh(["python3", root / "dev" / "bootstrap"], root)
    step("missing repository -> permission error", code == 3 and "permission error" in err
         and "not-a-real-token" not in out + err, exit=code, tail=err.strip().splitlines()[-2:])
    cfg.write_text(text)
    print(json.dumps({"ok": ok, "derived_repo": str(root), "steps": steps}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
