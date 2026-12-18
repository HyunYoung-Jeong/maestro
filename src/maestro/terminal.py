"""`maestro start` (spec 5): one tmux session per repository with four areas
(claude and codex calls followed live with `tail`, watch, status/questions). Re-running only attaches; opening or re-attaching
never starts a model or worker. iTerm2 enters it with `tmux -CC attach -t <name>`.

Only tmux options checked against `man tmux` of the installed 3.8a are used: -L, has-session -t,
new-session -d -s -P -F, split-window -h -v -t -P -F, select-layout -t tiled, send-keys -t,
attach -t. Every command is an argument array.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import MaestroError
from .artifacts import sha256
from .context import git

FLOW = "./dev/flow"


def session_name(root: Path) -> str:
    """Unique per repository: the git common dir (shared by its worktrees) hashed, plus its name."""
    common = Path(git(root, "rev-parse", "--git-common-dir").strip())
    common = (common if common.is_absolute() else root / common).resolve()
    base = common.parent.name if common.name == ".git" else common.name
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-")[:32] or "repo"
    return f"maestro-{base}-{sha256(str(common).encode())[:10]}"


RUN_ID_RE = re.compile(r"^r-[0-9a-f]{12}$")  # same pattern as cli.RUN_ID_RE


def _panes(run_id: str | None) -> list[str]:
    """Text typed into interactive shells: run ids are validated AND every value is shell-quoted."""
    r, f = shlex.quote(run_id or ""), shlex.quote(FLOW)
    watch = f"{f} watch {r}" if run_id else "echo " + shlex.quote(f"watch: {FLOW} watch RUN_ID")
    status = f"{f} status {r} && {f} questions {r}" if run_id else \
        "echo " + shlex.quote(f"status: {FLOW} status RUN_ID; {FLOW} questions RUN_ID")
    if not run_id:
        return ["echo " + shlex.quote(f"claude: {FLOW} tail RUN_ID --adapter claude"),
                "echo " + shlex.quote(f"codex: {FLOW} tail RUN_ID --adapter codex"), watch, status]
    # opening the session never starts a call: the run is driven by `drive`, these panes only follow it
    return [f"{f} tail {r} --adapter claude", f"{f} tail {r} --adapter codex", watch,
            f"{status} && echo " + shlex.quote(f"drive it: {FLOW} drive {run_id}")]


def start(root: Path, run_id: str | None = None, socket: str | None = None, dry_run: bool = False,
          attach: bool | None = None) -> dict:
    if run_id is not None and not RUN_ID_RE.match(run_id):
        raise MaestroError(f"invalid run id {run_id!r}", code="unknown_run")
    tm = ["tmux", *(["-L", socket] if socket else [])]
    name = session_name(root)
    target = f"={name}"
    hint = [*tm, "-CC", "attach", "-t", name]
    out = {"session": name, "socket": socket, "iterm2_hint": " ".join(hint), "attach": [*tm, "attach", "-t", target]}
    if not dry_run and shutil.which("tmux") is None:
        raise MaestroError("tmux is not installed", code="tmux_missing", **out)
    exists = not dry_run and subprocess.run([*tm, "has-session", "-t", target], cwd=root,
                                            capture_output=True).returncode == 0
    planned, panes = [], ["{pane_A}", "{pane_B}", "{pane_watch}", "{pane_status}"]

    def run(argv: list[str]) -> str:
        planned.append(argv)
        if dry_run:
            return ""
        p = subprocess.run(argv, cwd=root, capture_output=True, text=True)
        if p.returncode != 0:
            raise MaestroError(f"tmux {argv[len(tm)]} failed: {p.stderr.strip()}", code="tmux_error")
        return p.stdout.strip()

    if not exists:
        fmt = ["-P", "-F", "#{pane_id}"]
        a = run([*tm, "new-session", "-d", "-s", name, *fmt]) or panes[0]
        b = run([*tm, "split-window", "-h", "-t", a, *fmt]) or panes[1]
        w = run([*tm, "split-window", "-v", "-t", a, *fmt]) or panes[2]
        s = run([*tm, "split-window", "-v", "-t", b, *fmt]) or panes[3]
        run([*tm, "select-layout", "-t", a, "tiled"])
        for pane, cmd in zip((a, b, w, s), _panes(run_id)):
            run([*tm, "send-keys", "-t", pane, cmd, "Enter"])
    out.update(created=not exists and not dry_run, existed=exists, commands=planned, dry_run=dry_run)
    if attach is None:
        attach = sys.stdin.isatty() and sys.stdout.isatty()
    if attach and not dry_run:
        subprocess.run(out["attach"], cwd=root)
    return out
