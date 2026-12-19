"""OS-level reviewer isolation on macOS: an SBPL profile per reviewer attempt, applied by running
the CLI under `/usr/bin/sandbox-exec -f <profile>` (ADR-0008).

Profile: `(allow default)`, then reads and writes denied under the project root (which holds
`.maestro/`, the run dir and every worktree), the run dir, and every `maestro-packet-*` dir in the
temp dir; then reads re-allowed for the job's own packet only (later SBPL rules take precedence),
and the attempt's own stdout/stderr files (opened by the runtime inside the denied run dir) stay
usable: a write through an inherited fd is checked against the file's path too (`cat` fails).
For Codex every write is denied except its own CODEX_HOME and /dev/null, /dev/tty, /dev/fd/ (Codex's
own `-s read-only` sandbox cannot start inside another one, so under this profile it runs with
`-s danger-full-access` and the outer profile is the boundary). Paths are compared as realpaths
(/var is /private/var). A path that cannot be written as an SBPL literal is refused.

Verified on this Mac with claude 2.1.348 / codex-cli 0.177.4 (canary probes); other platforms
have no implementation: real reviewers there need `[review] isolation = "packet_only"`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from . import MaestroError

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MODES = ("os", "packet_only")
PACKET_PREFIX = "maestro-packet-"
OS_LABEL = "os_seatbelt (reads outside the packet denied)"
PACKET_LABEL = "packet_only (filesystem not OS-isolated)"
PROFILE_FILE = "sandbox.sb"


def system_tmp() -> str:
    """The system temp dir, whatever TMPDIR says (TMPDIR may point into the project)."""
    try:
        d = os.confstr("CS_DARWIN_USER_TEMP_DIR") if sys.platform == "darwin" else None
    except (ValueError, OSError):
        d = None
    return d or "/tmp"


STUDIO_PARENT = "maestro-studio"  # interactive reviewers' packets: one folder to trust once (ADR-0014)


def packet_dir(root: Path, name: str, studio: bool = False) -> Path:
    """A fresh `maestro-packet-<name>-*` dir in the system temp dir (`studio`: in its maestro-studio
    subdir), never inside the project: a model CLI started there must not find the project's
    instruction files above its cwd."""
    parent = Path(os.path.realpath(system_tmp()))
    if studio:
        parent = parent / STUDIO_PARENT
        parent.mkdir(mode=0o700, exist_ok=True)
    proj = Path(os.path.realpath(root))
    if parent == proj or parent.is_relative_to(proj):
        raise MaestroError(f"the system temp dir {parent} is inside the project", code="isolation_unavailable")
    d = Path(tempfile.mkdtemp(prefix=f"{PACKET_PREFIX}{name}-", dir=parent)).resolve()
    if d.is_relative_to(proj):  # paranoia: a symlinked temp dir
        os.rmdir(d)
        raise MaestroError(f"the packet dir {d} resolves inside the project", code="isolation_unavailable")
    return d


# Where credentials usually live: no reviewer or specialist needs them (F-04 of the v0.4.2 review).
# Relative to the home dir. A reviewer can still reach the network: the CLIs need their APIs.
SECRET_HOME_PATHS = (".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".config/gh", ".docker", ".kube",
                     ".npmrc", ".pypirc", ".config/gcloud", ".azure")


def secret_paths() -> tuple[str, ...]:
    home = Path.home()
    return tuple(str(home / p) for p in SECRET_HOME_PATHS)


# What in ~/.codex an interactive Codex reviewer may not write: everything later sessions load or run
# (instructions, settings, rules, skills, plugins, memories, goals, plans, packages, tools). A denylist:
# an allowlist of the session files (sessions, logs, state, caches) did not let codex-cli 0.177.4 start a
# thread under the seatbelt, and which write it needed left no trace (ADR-0017).
CODEX_STEERING = ("AGENTS.md", "AGENTS.override.md", "config.toml", "rules", "skills", "plugins", "prompts",
                  "hooks", "hooks.json", "memories", "memories_1.sqlite", "memories_1.sqlite-wal",
                  "memories_1.sqlite-journal", "goals_1.sqlite", "goals_1.sqlite-wal", "goals_1.sqlite-shm",
                  "goals_1.sqlite-journal", "plans", "packages", "vendor_imports", "node_repl/repl", "computer-use",
                  "code-review-plugin", "browser", "worktrees", "chrome-native-hosts-v2.json",
                  "cloud-config-bundle-cache.json")


def codex_home() -> Path:
    """The human's Codex home, as the interactive app gets it (the pane inherits this environment)."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def for_adapter(spec: "Spec", adapter: str, interactive: bool = False) -> tuple["Spec", list[str], list[str]]:
    """(spec with the OTHER provider's settings denied too, single files still readable, paths whose
    writes are denied although a writable dir holds them).
    - headless Codex: its CODEX_HOME is a temp dir, so ~/.codex is denied except auth.json;
    - interactive Codex: the app runs with the human's ~/.codex (with a fresh home the codex-cli 0.177.4
      TUI starts an app server that needs `ps`, which the seatbelt refuses), so ~/.codex stays readable and
      writable, except CODEX_STEERING (F-01): the third value is that no-write list;
    - Claude: none of ~/.codex; ~/.claude stays readable (its settings and sign-in state)."""
    home = Path.home()
    claude = (str(home / ".claude"), str(home / ".claude.json"))
    if adapter == "codex" and interactive:
        return replace(spec, deny=(*spec.deny, *claude)), [], [str(codex_home() / p) for p in CODEX_STEERING]
    if adapter == "codex":
        return replace(spec, deny=(*spec.deny, str(home / ".codex"), *claude)), [str(home / ".codex" / "auth.json")], []
    if adapter == "claude":
        return replace(spec, deny=(*spec.deny, str(home / ".codex"))), [], []
    return spec, [], []


class Unavailable(Exception):
    """OS isolation cannot be applied (no sandbox-exec, not macOS, or an unusable path)."""


@dataclass(frozen=True)
class Spec:
    deny: tuple[str, ...]   # subpaths: no reads, no writes
    packet: str             # the job's own packet dir: readable


def problem() -> str | None:
    """Why OS isolation is unavailable here (None if it is available)."""
    if sys.platform != "darwin":
        return f"OS reviewer isolation is implemented for macOS only (platform {sys.platform})"
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return f"{SANDBOX_EXEC} not found"
    return None


def _real(p) -> str:
    real = os.path.realpath(p)
    if any(c in real for c in '"\\') or any(ord(c) < 32 or ord(c) == 127 for c in real):
        raise Unavailable(f"path {real!r} cannot be written into a sandbox profile")
    return real


def _lit(p) -> str:
    return f'"{_real(p)}"'


def profile(spec: Spec, write_only: list | None = None, io_files: list | None = None,
            read_files: list | None = None, no_write: list | None = None) -> str:
    """The SBPL text for one reviewer attempt. `write_only` (Codex): deny every write except
    these subpaths and the tty/null/fd devices. `io_files`: the attempt's stdout/stderr files.
    `read_files`: single files readable although a denied path holds them (Codex's auth.json)."""
    packet = _real(spec.packet)
    lines = ["(version 1)", "(allow default)"]
    deny = [*spec.deny, *secret_paths()]  # also those created later: a missing path is denied as well
    lines += [f"(deny file-read* file-write* (subpath {_lit(p)}))" for p in deny]
    lines.append(f'(deny file-read* file-write* (regex #"/{PACKET_PREFIX}"))')  # every packet, wherever it lives
    if write_only is not None:
        allowed = " ".join(f"(subpath {_lit(p)})" for p in write_only)
        lines += ["(deny file-write*)",
                  f'(allow file-write* {allowed} (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/"))']
    lines.append(f"(allow file-read* (subpath {_lit(packet)}))")  # ...but its own, read-only
    if read_files:
        lines.append("(allow file-read* " + " ".join(f"(literal {_lit(p)})" for p in read_files) + ")")
    if no_write:  # after the write_only allowance: the later rule wins
        lines.append("(deny file-write* " + " ".join(f"(subpath {_lit(p)})" for p in no_write) + ")")
    if io_files:
        lines.append("(allow file-read* file-write* " + " ".join(f"(literal {_lit(p)})" for p in io_files) + ")")
    return "\n".join(lines) + "\n"


def wrapper(spec: Spec, attempt_dir: Path, write_only: list | None = None, io: tuple = ("stdout", "stderr"),
            read_files: list | None = None, no_write: list | None = None) -> list[str]:
    """Write the attempt's profile and return the argv prefix. Raises Unavailable. `io`: the
    attempt's own files the CLI may use (base.run_cli's stdout/stderr; the interactive app's prompt)."""
    if why := problem():
        raise Unavailable(why)
    attempt_dir = Path(attempt_dir)
    text = profile(spec, write_only, [attempt_dir / n for n in io], read_files, no_write)
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / PROFILE_FILE).write_text(text, "utf-8")  # read by sandbox-exec before it applies
    return [SANDBOX_EXEC, "-f", str(attempt_dir / PROFILE_FILE)]


def doctor() -> dict:
    """Presence of sandbox-exec and one harmless local run: /usr/bin/true under a trivial profile."""
    if why := problem():
        return {"available": False, "reason": why}
    with tempfile.TemporaryDirectory() as d:
        prof = Path(d) / PROFILE_FILE
        prof.write_text("(version 1)\n(allow default)\n")
        proc = subprocess.run([SANDBOX_EXEC, "-f", str(prof), "/usr/bin/true"], capture_output=True, text=True)
    return {"available": proc.returncode == 0, "path": SANDBOX_EXEC,
            **({"reason": proc.stderr.strip()[-300:]} if proc.returncode else {})}
