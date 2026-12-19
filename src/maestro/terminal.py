"""`maestro start` (spec 5): one tmux session per repository; one window per run (named by the run id,
`main` without one) with four areas: claude and codex calls followed live with `tail`, watch,
status/questions. `start --run` for another run adds its window and switches to it; earlier windows,
and any `drive` running in them, are left alone. Re-running for the same run only switches and
attaches. Opening or re-attaching never starts a model or worker. iTerm2 enters it with `tmux -CC attach -t <name>`.

Only tmux options checked against `man tmux` of the installed 3.8a are used: -L, has-session -t,
new-session -d -s -n -P -F, new-window -d -t -n -P -F, list-windows -t -F, select-window -t,
split-window -h -v -t -P -F, select-layout -t tiled, send-keys -t, attach -t. Every command is an argument array.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import MaestroError
from .artifacts import replace_file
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
    window = run_id or "main"

    def run(argv: list[str]) -> str:
        planned.append(argv)
        if dry_run:
            return ""
        p = subprocess.run(argv, cwd=root, capture_output=True, text=True)
        if p.returncode != 0:
            raise MaestroError(f"tmux {argv[len(tm)]} failed: {p.stderr.strip()}", code="tmux_error")
        return p.stdout.strip()

    def build(first: list[str]) -> None:
        fmt = ["-P", "-F", "#{pane_id}"]
        a = run([*first, *fmt]) or panes[0]
        b = run([*tm, "split-window", "-h", "-t", a, *fmt]) or panes[1]
        w = run([*tm, "split-window", "-v", "-t", a, *fmt]) or panes[2]
        s = run([*tm, "split-window", "-v", "-t", b, *fmt]) or panes[3]
        run([*tm, "select-layout", "-t", a, "tiled"])
        for pane, cmd in zip((a, b, w, s), _panes(run_id)):
            run([*tm, "send-keys", "-t", pane, cmd, "Enter"])

    added = False
    if not exists:
        build([*tm, "new-session", "-d", "-s", name, "-n", window])
    elif run_id:  # a run's own window: added once, then only selected (older windows keep running)
        names = run([*tm, "list-windows", "-t", target, "-F", "#{window_name}"]).splitlines()
        if window not in names:
            build([*tm, "new-window", "-d", "-t", f"{target}:", "-n", window])
            added = True
        run([*tm, "select-window", "-t", f"{target}:={window}"])
    out.update(created=not exists and not dry_run, existed=exists, window=window, window_added=added,
               commands=planned, dry_run=dry_run)
    if attach is None:  # inside tmux already: select-window has switched the view; attach would nest
        attach = sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("TMUX")
    if attach and not dry_run:
        subprocess.run(out["attach"], cwd=root)
    return out


# --- the studio: the real CLI apps side by side (ADR-0014) -------------------------------------------
# One window `studio` per repository session: the conductor (agy, the human talks to it), the claude and
# codex panes where interactive-controller tasks run the real apps, and a console where `drive` runs.
# Extra tmux 3.8a commands (checked against `man tmux`): respawn-pane -k -c -t (shell-command),
# send-keys -l (literal text), capture-pane -p -t, list-panes -t -F.
STUDIO = "studio"
STUDIO_PANES = ("conductor", "claude", "console", "codex")
SHELLS = {"zsh", "bash", "sh", "fish", "dash", "ksh", "tcsh", "csh"}


def studio_file(root: Path) -> Path:
    return root / ".maestro" / "studio.json"


def _tm(socket: str | None) -> list[str]:
    return ["tmux", *(["-L", socket] if socket else [])]


def tmux(socket: str | None, *args: str, cwd: Path | None = None, check: bool = True,
         timeout: float | None = None) -> str:
    try:
        p = subprocess.run([*_tm(socket), *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MaestroError(f"tmux {args[0]} timed out after {timeout}s", code="tmux_error") from None
    if check and p.returncode != 0:
        raise MaestroError(f"tmux {args[0]} failed: {p.stderr.strip()}", code="tmux_error")
    return p.stdout.strip() if p.returncode == 0 else ""


def conductor_command() -> str:
    """agy in accept-edits mode (it asks the human before every shell command); no prompt, so opening
    the studio makes no model call. agy reads AGENTS.md, which says what the conductor does."""
    if shutil.which("agy") is None:
        return "echo " + shlex.quote("conductor: agy is not installed; run ./dev/flow commands here yourself")
    return "agy --mode accept-edits"


# Started idle (no prompt, so no model call) when the studio opens: each app asks whether to trust this
# repository now, while the human is here, instead of holding up the first run. Runs replace the idle app.
IDLE_APPS = {"claude": ["claude", "--setting-sources", "project", "--strict-mcp-config", "--disable-slash-commands"],
             "codex": ["codex"]}


def app_command(name: str) -> str:
    note = f"{name}: interactive tasks run here. If it asks whether to trust this folder, answer now."
    if shutil.which(name) is None:
        return "echo " + shlex.quote(f"{name}: interactive tasks run {name} here ({name} is not installed)")
    return "echo " + shlex.quote(note) + " && " + shlex.join(IDLE_APPS[name])


def _studio_panes(name: str, socket: str | None, root: Path) -> dict | None:
    """The recorded studio panes if every one still exists in this session's studio window."""
    f = studio_file(root)
    try:
        doc = __import__("json").loads(f.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if doc.get("session") != name or doc.get("socket") != socket:
        return None
    live = set(tmux(socket, "list-panes", "-t", f"={name}:={STUDIO}", "-F", "#{pane_id}", check=False).split())
    panes = doc.get("panes") or {}
    return doc if set(STUDIO_PANES) <= set(panes) and set(panes.values()) <= live else None


def studio(root: Path, socket: str | None = None, attach: bool | None = None, drive_run: str | None = None) -> dict:
    """Open (or re-use) the studio window and select it. `drive_run`: type `drive RUN` into the console
    (the one explicit way this command starts work). Returns the session, socket and pane ids."""
    if drive_run is not None and not RUN_ID_RE.match(drive_run):
        raise MaestroError(f"invalid run id {drive_run!r}", code="unknown_run")
    if shutil.which("tmux") is None:
        raise MaestroError("tmux is not installed", code="tmux_missing")
    import fcntl
    name, tm = session_name(root), _tm(socket)
    target = f"={name}"
    studio_file(root).parent.mkdir(parents=True, exist_ok=True)
    with open(studio_file(root).with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two workers opening the first studio: one builds it, the other reuses it
        doc, created = _open_studio(root, socket, name, tm, target)
        if drive_run is not None:  # under the lock: a second start --drive sees the first one's command
            _drive_in_console(socket, root, doc["panes"]["console"], drive_run)
    tmux(socket, "select-window", "-t", f"{target}:={STUDIO}", cwd=root)
    out = {**doc, "created": created, "drive": drive_run, "attach": [*tm, "attach", "-t", target]}
    if attach is None:
        attach = sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("TMUX")
    if attach:
        subprocess.run(out["attach"], cwd=root)
    return out


def _console_command(socket: str | None, root: Path, pane: str) -> str:
    return tmux(socket, "display-message", "-p", "-t", pane, "#{pane_current_command}", cwd=root)


def _is_shell(command: str) -> bool:
    return re.sub(r"-[0-9.]+$", "", command.lstrip("-")) in SHELLS  # -zsh (login), zsh-5.9 (versioned)


def _drive_in_console(socket: str | None, root: Path, pane: str, run_id: str) -> None:
    busy = _console_command(socket, root, pane)
    if not _is_shell(busy):  # never type into a drive (or anything else) still running there
        raise MaestroError(f"the console pane is busy ({busy or 'unknown'}): wait for it or stop it, then run "
                           "start --drive again", code="console_busy", command=busy)
    tmux(socket, "send-keys", "-t", pane, f"{shlex.quote(FLOW)} drive {run_id}", "Enter", cwd=root)
    for _ in range(20):  # hold the lock until the command has started (or already ended: it failed at once)
        time.sleep(0.1)
        if not _is_shell(_console_command(socket, root, pane)):
            break


def _open_studio(root: Path, socket: str | None, name: str, tm: list[str], target: str) -> tuple[dict, bool]:
    """Under the studio lock: the recorded studio if intact, else a new window (removed again if
    building it fails half way). Returns (doc, created)."""
    import json
    exists = subprocess.run([*tm, "has-session", "-t", target], cwd=root, capture_output=True).returncode == 0
    doc = _studio_panes(name, socket, root) if exists else None
    if doc is not None:
        return doc, False
    windows = tmux(socket, "list-windows", "-t", target, "-F", "#{window_name}", cwd=root).splitlines() if exists else []
    if STUDIO in windows:
        raise MaestroError("the studio window exists but its panes are not the recorded ones: close it "
                           f"(tmux kill-window -t {name}:{STUDIO}) and run start again", code="tmux_error")
    fmt = ["-P", "-F", "#{pane_id}"]
    first = ["new-session", "-d", "-s", name, "-n", STUDIO] if not exists else \
            ["new-window", "-d", "-t", f"{target}:", "-n", STUDIO]
    a = tmux(socket, *first, *fmt, cwd=root)
    try:
        b = tmux(socket, "split-window", "-h", "-t", a, *fmt, cwd=root)
        c = tmux(socket, "split-window", "-v", "-t", a, *fmt, cwd=root)
        d = tmux(socket, "split-window", "-v", "-t", b, *fmt, cwd=root)
        tmux(socket, "select-layout", "-t", a, "tiled", cwd=root)
    except MaestroError:  # never leave a half-built studio that the next start refuses
        tmux(socket, "kill-window", "-t", a, cwd=root, check=False)
        raise
    panes = dict(zip(STUDIO_PANES, (a, b, c, d)))
    hint = shlex.quote
    for role, cmd in (("conductor", conductor_command()),
                      ("claude", app_command("claude")),
                      ("codex", app_command("codex")),
                      ("console", "echo " + hint(f"console: runs are driven here ({FLOW} drive RUN_ID)"))):
        tmux(socket, "send-keys", "-t", panes[role], cmd, "Enter", cwd=root)
    doc = {"schema_version": 1, "session": name, "socket": socket, "window": STUDIO, "panes": panes}
    replace_file(studio_file(root), (json.dumps(doc, indent=2) + "\n").encode())  # readers never see half of it
    return doc, True
