"""Interactive controller (ADR-0014): a task's lead and its reviews run in the real Claude Code / Codex
app, in the studio's claude or codex pane, instead of headless calls. Same contract as the headless
adapters (`implement` / `review` return an InvocationResult; the runtime then checks the real diff,
commits, validates findings and decides exactly as for headless calls).

- Launch: `respawn-pane -k` starts the app with a one-line message pointing at the prompt file. The
  same task's later lead rounds are typed into the running app (`send-keys -l`), so the human watches
  one conversation. A review, another task or another run starts a fresh app. A lock per pane keeps
  a second job from replacing an app that is mid-turn (it waits its turn).
- Done signal, appended as one JSON line per finished turn to the launch's signal file (the launching
  attempt's `stdout`): Claude's Stop hook (`--settings`; verified on 2.1.352) and Codex's `notify`
  program (verified on 0.177.4). Codex also notifies for side turns (title generation), so its turn
  is the one whose input is exactly the message sent (the title turn quotes it inside its own
  prompt; the `[maestro:<attempt>:<n>]` marker keeps messages unique); Claude's by its session id.
- The app runs with the human's own CLI setup (their folder trust; Codex's own config), unlike the
  isolated headless calls. Claude gets `--setting-sources project`, no MCP servers, no slash
  commands (`--safe-mode` would disable the Stop hook too). Claude's dollar cap (`--max-budget-usd`)
  exists only with `-p`: interactive calls are limited by `[review] interactive_timeout_seconds` and
  the run's call and round caps instead.
- A reviewer runs in its packet dir (under the system temp dir's maestro-studio folder: trusted once)
  with the same OS sandbox as headless reviewers and read-only tools; its findings are the JSON in
  its last message, checked against the schema (one follow-up asks again if it is not valid JSON).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .. import MaestroError
from .. import terminal
from ..artifacts import replace_file
from .. import sandbox as sb
from .base import Budget, EFFORT_FLAGS, InvocationResult, Refusal, check_payload, new_result, resolve_model

DEFAULT_TIMEOUT_S = 1800
POLL_S = 1.0
LEAD_TOOLS = "Read,Edit,Write,Glob,Grep"   # as the headless lead (ADR-0006): no Bash, the runtime runs checks
REVIEW_TOOLS = "Read,Grep,Glob"            # as the headless reviewer (claude.REVIEW_ISO)
PROMPT = "prompt.txt"
SIGNAL = "stdout"   # the launching attempt's stdout: base.run_cli's name, writable under the sandbox profile


def _state_dir(root: Path) -> Path:
    return root / ".maestro" / "studio"


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


CONTROLLER_FILE = "controller"
SETTLE_LOCK_S = 5
SETTLE_TMUX_S = 10
GONE_MARKS = ("can't find", "no server running", "error connecting")  # tmux: the pane or server is gone


def is_interactive_attempt(attempt: Path) -> bool:
    return (Path(attempt) / CONTROLLER_FILE).is_file()


def settle(root: Path, attempt: Path) -> None:
    """Restart of a job whose worker died: stop the app this attempt launched (its pane goes back to a
    shell) and forget its session, so no later call continues it. An app another call launched since
    is left alone."""
    signal = str(Path(attempt) / SIGNAL)
    for state_file in _state_dir(root).glob("*.json"):
        if _load(state_file).get("signal") != signal:
            continue
        try:  # under the pane lock, so no other call launches its app in between
            with Interactive(root, state_file.stem)._pane_lock(time.monotonic() + SETTLE_LOCK_S):
                state = _load(state_file)  # again, under the lock
                if state.get("signal") != signal:
                    continue
                try:  # bounded, and a failure is not "gone": only tmux saying so is
                    started = terminal.tmux(state.get("socket"), "display-message", "-p", "-t", state["pane"],
                                            "#{pane_start_command}", timeout=SETTLE_TMUX_S)
                    if state.get("launch") and state["launch"] in started:
                        terminal.tmux(state.get("socket"), "respawn-pane", "-k", "-t", state["pane"],
                                      'exec "${SHELL:-/bin/sh}"', timeout=SETTLE_TMUX_S)
                except MaestroError as e:
                    if not any(m in str(e) for m in GONE_MARKS):
                        raise MaestroError(f"could not stop the {state_file.stem} app of {Path(attempt).name}: {e}",
                                           code="attempt_state_unknown", attempt_id=Path(attempt).name) from None
                replace_file(state_file, b"{}")
        except TimeoutError:
            raise MaestroError(f"the {state_file.stem} pane is busy; retry the restart", code="attempt_state_unknown",
                               attempt_id=Path(attempt).name) from None


def timeout_s(root: Path) -> float:
    from ..reviews import config
    t = config(root).get("review", {}).get("interactive_timeout_seconds", DEFAULT_TIMEOUT_S)
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not t > 0:
        raise MaestroError("[review] interactive_timeout_seconds must be a positive finite number", code="invalid_config")
    return float(t)


def _signal_lines(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.split("\n"):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


# The footer of a menu or dialog waiting for a choice (seen: Claude Code's trust and permission dialogs,
# Codex's trust prompt, rate-limit "switch model?" menu and "update available" menu). Text typed into the
# pane would answer it.
MODAL_MARKS = ("enter to confirm", "enter select", "enter to select", "enter continue", "esc to cancel",
               "esc back", "esc skip")


# What an app prints when its plan's usage limit stops a turn (seen: codex-cli 0.177.4, "You've hit your
# usage limit. ... try again at 7:07 PM."). The turn never ends, so no done signal would come.
LIMIT_MARKS = ("you’ve hit your usage limit", "you've hit your usage limit")
SCREEN_CHECK_S = 5


def _lead(line: str) -> str:
    """A screen line without its leading glyphs and spaces ("■ ", "  "), lower-cased."""
    return re.sub(r"^\W+", "", line.lower())


def limit_line(screen: str) -> str | None:
    """The usage-limit banner in the pane's last lines, if any: a line that STARTS with the app's
    wording (a line of code or prose that only mentions it does not count)."""
    tail = [line.strip() for line in screen.splitlines() if line.strip()][-15:]
    return next((line for line in tail if any(_lead(line).startswith(m) for m in LIMIT_MARKS)), None)


def modal(screen: str) -> bool:
    """The pane's last lines show a menu waiting for a choice."""
    tail = [line for line in screen.splitlines() if line.strip()][-8:]
    return any(_lead(line).startswith(mark) for line in tail for mark in MODAL_MARKS)  # a footer starts its line


_BOX = re.compile(r"^[\s\u2500-\u257f]+|[\s\u2500-\u257f]+$")  # spaces and box-drawing borders (Claude's input box)
# A line that starts with one of these is content, not the footer under the input box: a prompt line
# (the human's own text in the box) or an app's output or status line.
CONTENT_MARKS = (">", "›", "❯", "•", "⏺", "●", "■", "✻", "⎿", "└")
INPUT_TAIL = 5  # the input box (a narrow pane wraps it over lines) and the footer under it


def _lines(screen: str) -> list[str]:
    return [line for line in (_BOX.sub("", raw) for raw in screen.splitlines()) if line]


def unsent(screen: str, marker: str) -> bool:
    """The typed message provably still sits at the end of the app's input box: its marker ends a line
    near the bottom (rejoined when a narrow pane wrapped it), nothing is typed after it, only footer
    lines follow, and the app shows no running turn, menu or usage limit. A marker further up, or
    followed by a prompt or output line, is history: the box may hold the human's own text."""
    if "esc to interrupt" in screen.lower() or modal(screen) or limit_line(screen) is not None:
        return False
    tail = _lines(screen)[-INPUT_TAIL:]
    for k in range(len(tail) - 1, -1, -1):
        if "".join(tail[:k + 1]).endswith(marker):
            return not any(line.startswith(CONTENT_MARKS) for line in tail[k + 1:])
    return False


def _draft_after(screen: str, marker: str) -> bool:
    """Below the line the marker ends (near the bottom), a prompt line holds text."""
    tail = _lines(screen)[-INPUT_TAIL:]
    k = next((k for k in range(len(tail)) if marker in "".join(tail[:k + 1])), None)
    return k is not None and any(re.match(r"[>›❯]\s*\S", line) for line in tail[k + 1:])


SUBMIT_PAUSE_S = 0.5


def _submit(sock, pane: str, message: str, marker: str, deadline: float, exited, done, say, tries: int = 2) -> None:
    """Type the message, then Enter. The apps take keys that arrive together as a paste, where Enter is
    a new line and not a submit (seen in codex-cli 0.177.4): pause first. Right before EVERY Enter (the
    first one too) check: time left, the app still alive (`exited`), no end of THIS request's turn
    (`done`), no menu (wait for the human, never answer it) or usage limit, and the message provably
    still at the end of the input box (`unsent`). While it is, press Enter again, up to `tries` times.
    When the screen cannot prove it, send no key and tell the human (`say`)."""
    terminal.tmux(sock, "send-keys", "-t", pane, "-l", message)
    time.sleep(SUBMIT_PAUSE_S)
    told = False
    for n in range(tries + 1):
        while True:
            if time.monotonic() >= deadline or exited() or done():
                return
            screen = terminal.tmux(sock, "capture-pane", "-p", "-t", pane, check=False)
            if not modal(screen):
                break
            if not told:
                say("shows a menu: answer it there; the typed message waits (no key is sent to a menu)")
                told = True
            time.sleep(max(0.0, min(POLL_S, deadline - time.monotonic())))
        if limit_line(screen) is not None:
            return  # the turn's wait spots it and fails
        if not unsent(screen, marker):
            # sent; unless the text was never seen at the box's end, or no turn runs and a prompt line
            # with text follows it (the human's draft? the message not taken?): who typed what is unclear
            if n == 0 or ("esc to interrupt" not in screen.lower() and _draft_after(screen, marker)):
                say(f"could not prove the message {marker} was submitted: no key was sent; "
                    "if it still waits in the input box, press Enter there")
            return
        terminal.tmux(sock, "send-keys", "-t", pane, "Enter")
        time.sleep(SUBMIT_PAUSE_S * 2)


def _finished(doc: dict, name: str, session: str, message: str) -> bool:
    """`doc` (a signal line) is the end of the turn of `message`: Claude's Stop for its session; Codex's
    turn whose input IS the message (its title turn quotes it inside its own prompt)."""
    if name == "claude":
        return doc.get("hook_event_name") == "Stop" and doc.get("session_id") == session
    return doc.get("type") == "agent-turn-complete" and \
        any(str(m).strip() == message for m in doc.get("input-messages") or [])


def last_json(text: str):
    """The JSON object a reviewer's last message ENDS with: the whole text, a closing ```json fence,
    or the shortest trailing {...} that parses. An earlier example in the reply is never taken.
    None if the reply does not end with a JSON object."""
    text = text.strip()
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*\n(.*?)```\Z", text, re.S)
    if fence:
        candidates.append(fence.group(1))
    start = text.rfind("{")
    while start != -1:
        candidates.append(text[start:].strip())
        start = text.rfind("{", 0, start)
    for c in candidates:
        try:
            doc = json.loads(c)
        except ValueError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


class Interactive:
    """One provider's pane in the studio. `name` is the adapter ("claude" or "codex")."""

    def __init__(self, root: Path, name: str, out=None):
        self.root, self.name = Path(root), name
        self.say = out or (lambda m: print(m, file=sys.stderr, flush=True))
        self._held = 0  # the pane lock is reentrant within this object (a review holds it across its turns)

    # -- pane and app ------------------------------------------------------------------------------
    def _studio(self) -> dict:
        doc = _load(terminal.studio_file(self.root))
        if doc and terminal._studio_panes(doc["session"], doc.get("socket"), self.root):
            return doc
        return terminal.studio(self.root, socket=doc.get("socket"), attach=False)

    @contextmanager
    def _pane_lock(self, deadline: float):
        """Wait for the pane until `deadline` (monotonic), then raise TimeoutError. Released when the
        file closes, also if this process dies."""
        if self._held:
            self._held += 1
            try:
                yield
            finally:
                self._held -= 1
            return
        d = _state_dir(self.root)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{self.name}.lock", "w") as f:
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"the {self.name} pane stayed busy with another job") from None
                    time.sleep(POLL_S)
            self._held = 1
            try:
                yield
            finally:
                self._held = 0

    def _launch_cmd(self, argv: list[str], env: dict, signal: Path, launch: str) -> str:
        exited = json.dumps({"maestro_exited": launch})
        envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
        return (f"{'/usr/bin/env ' + envs + ' ' if envs else ''}{shlex.join(argv)}; "
                f"printf '%s\\n' {shlex.quote(exited)} >> {shlex.quote(str(signal))}; "
                f"echo; echo {shlex.quote('[maestro] ' + self.name + ' session ended')}; exec \"${{SHELL:-/bin/sh}}\"")

    def _argv(self, role_cfg: dict, signal: Path, session: str, workdir: Path, attempt: Path,
              message: str, review: bool) -> list[str]:
        model, flags = resolve_model(role_cfg, self.name, EFFORT_FLAGS[self.name])
        exe = shutil.which(self.name)
        if exe is None:
            raise Refusal("unconfigured", f"{self.name!r} not found on PATH")
        if self.name == "claude":
            hook = f"/bin/cat >> {shlex.quote(str(signal))}; echo >> {shlex.quote(str(signal))}"
            settings = json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": hook}]}]}})
            mode = ["--permission-mode", "default", "--tools", REVIEW_TOOLS] if review else \
                   ["--permission-mode", "acceptEdits", "--tools", LEAD_TOOLS]
            return [exe, "--session-id", session, "--model", model, *flags, "--setting-sources", "project",
                    "--strict-mcp-config", "--disable-slash-commands", *mode,
                    # a lead's later prompts are written to sibling attempt dirs of its task; a reviewer's
                    # prompt is in its packet dir (its cwd)
                    *([] if review else ["--add-dir", str(attempt.parent)]),
                    "--settings", settings, message]
        script = f"printf '%s\\n' \"$1\" >> {shlex.quote(str(signal))}"
        notify = json.dumps(["/bin/sh", "-c", script, "sh"])  # codex appends the event JSON as the last argument
        # a reviewer: Codex's own sandbox cannot start inside the OS profile (ADR-0008), which is the boundary
        sandbox = ["-s", "danger-full-access"] if review else ["-s", "workspace-write"]
        return [exe, "-m", model, *flags, *sandbox, "-a", "never", "-c", f"notify={notify}",
                "-C", str(workdir), message]

    # -- one turn ----------------------------------------------------------------------------------
    def _turn(self, res: InvocationResult, role_cfg: dict, key: str, workdir: Path, prompt: str,
              out_dir: Path, timeout: float, *, review: bool = False, isolation: sb.Spec | None = None,
              continue_only: bool = False) -> str | None:
        """Send `prompt` (via its file) to the app for `key`, launching it if needed; wait for the turn.
        Returns the app's last message, or None after recording a failure on `res`."""
        attempt = Path(out_dir) / res.attempt_id
        attempt.mkdir(parents=True, exist_ok=True)
        (attempt / "adapter").write_text(self.name, "utf-8")
        (attempt / CONTROLLER_FILE).write_text("interactive", "utf-8")  # settle() recognizes it on restart
        n = len(list(attempt.glob(f"{PROMPT}*")))
        pfile = attempt / (PROMPT if n == 0 else f"{PROMPT}.{n}")
        pfile.write_text(prompt, "utf-8")
        readable = pfile
        if review and self.name == "claude" and not continue_only:  # a follow-up is typed in full  # in its (trusted) packet dir: no --add-dir, which Claude
            readable = Path(workdir) / f".maestro-{pfile.name}"  # Code 2.1.353 asks about for each new dir
            readable.write_text(prompt, "utf-8")
            # not in the packet manifest (it is not reviewed content): its origin and hash go in the result
            res.extra["prompt_copy"] = {"path": str(readable), "source": str(pfile),
                                        "sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        marker = f"[maestro:{res.attempt_id}:{n}]"
        # a follow-up into a running sandboxed app is typed in full: its profile allows only the files of its launch
        message = f"{' '.join(prompt.split())} {marker}" if continue_only else \
            f"Read the file {readable} and do exactly what it says. {marker}"
        res.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        t0 = time.monotonic()  # the timeout covers waiting for the pane too
        try:
            with self._pane_lock(t0 + timeout):
                return self._locked_turn(res, role_cfg, key, workdir, attempt, pfile, message, timeout, t0,
                                         review, isolation, continue_only)
        except TimeoutError as e:
            res.duration_s = round(time.monotonic() - t0, 3)
            res.fail("timeout", str(e))
            return None

    def _alive(self, state: dict, studio: dict, lines: list[dict]) -> bool:
        """The recorded app is still the one running in this studio's pane: same tmux server, session
        and pane, the pane was started with this launch's command, and no exit was recorded."""
        launch = state.get("launch")
        if not launch or any(d.get("maestro_exited") == launch for d in lines):
            return False
        if (state.get("socket"), state.get("tmux_session"), state.get("pane")) != \
                (studio.get("socket"), studio["session"], studio["panes"][self.name]):
            return False
        started = terminal.tmux(studio.get("socket"), "display-message", "-p", "-t", state["pane"],
                                "#{pane_start_command}", check=False)
        return launch in started

    def _wait_for_input(self, sock, pane: str, t0: float, timeout: float, signal: Path, launch: str) -> str:
        """Wait until the pane shows no menu; tell the human once. "ok", "exited" (the app ended while
        its menu stayed on screen) or "timeout"."""
        told = False
        while modal(terminal.tmux(sock, "capture-pane", "-p", "-t", pane, check=False)):
            if any(d.get("maestro_exited") == launch for d in _signal_lines(signal)):
                return "exited"
            if not told:
                self.say(f"[maestro] the {self.name} pane shows a menu: answer it there; the next message waits")
                told = True
            if time.monotonic() - t0 >= timeout:
                return "timeout"
            time.sleep(max(0.0, min(POLL_S, t0 + timeout - time.monotonic())))
        return "ok"

    def _locked_turn(self, res, role_cfg, key, workdir, attempt, pfile, message, timeout, t0,
                     review, isolation, continue_only):
        studio = self._studio()
        pane, sock = studio["panes"][self.name], studio.get("socket")
        state_file = _state_dir(self.root) / f"{self.name}.json"
        state = _load(state_file)
        signal = Path(state.get("signal") or attempt / SIGNAL)
        lines = _signal_lines(signal)  # one snapshot: liveness and the offset come from the same read
        alive = self._alive(state, studio, lines)
        start = len(lines)
        if state.get("key") == key and alive:
            # a menu in the app (a rate-limit prompt, a permission dialog) would swallow the typed text
            waited = self._wait_for_input(sock, pane, t0, timeout, signal, state["launch"])
            if waited != "ok":
                res.duration_s = round(time.monotonic() - t0, 3)
                if waited == "exited":
                    res.fail("aborted", f"the {self.name} app exited while it showed a menu")
                    replace_file(state_file, b"{}")
                else:
                    res.fail("timeout", f"the {self.name} app showed a menu until the timeout; answer it in its pane")
                return None
            # one snapshot after the wait: the app may have exited meanwhile, and an end of turn that came
            # while we waited (the human used the app) is not this turn's
            lines = _signal_lines(signal)
            if any(d.get("maestro_exited") == state["launch"] for d in lines):
                res.duration_s = round(time.monotonic() - t0, 3)
                res.fail("aborted", f"the {self.name} app exited before the message was sent")
                replace_file(state_file, b"{}")
                return None
            if time.monotonic() - t0 >= timeout:  # the menu cleared after the deadline
                res.duration_s = round(time.monotonic() - t0, 3)
                res.fail("timeout", f"no time left to send the message after {timeout:.0f}s")
                return None
            start = len(lines)
            _submit(sock, pane, message, message.rsplit(" ", 1)[-1], t0 + timeout,  # the marker ends it
                    lambda: not self._alive(state, studio, _signal_lines(signal)),
                    lambda: any(_finished(d, self.name, state["session"], message)
                                for d in _signal_lines(signal)[start:]),
                    lambda m: self.say(f"[maestro] the {self.name} pane {m}"))
            res.argv = ["<send-keys>", f"<prompt: {pfile}>"]
            res.extra["continued"] = True
        elif continue_only:
            res.fail("aborted", f"the {self.name} app of this turn is no longer running")
            return None
        else:
            signal, start = attempt / SIGNAL, 0
            signal.touch()
            state = {"key": key, "session": str(uuid.uuid4()) if self.name == "claude" else "",
                     "launch": uuid.uuid4().hex[:12], "signal": str(signal), "socket": sock,
                     "tmux_session": studio["session"], "pane": pane}
            try:
                argv = self._argv(role_cfg, signal, state["session"], workdir, attempt, message, review)
                if isolation is not None:  # the headless reviewer's OS profile, plus the prompt file
                    # Codex writes only its home, and nothing there that later sessions load or run (F-01)
                    names = [SIGNAL, "stderr", *(p.name for p in attempt.glob(f"{PROMPT}*")
                                                 if self.name == "codex")]  # Claude reads its copy in its cwd
                    spec, readable, steering = sb.for_adapter(isolation, self.name, interactive=True)
                    argv = [*sb.wrapper(spec, attempt, [str(sb.codex_home())] if self.name == "codex" else None,
                                        io=tuple(names), read_files=readable, no_write=steering), *argv]
                    res.extra["sandbox"] = "outer_seatbelt"
            except Refusal as r:
                res.fail(r.kind, r.detail)
                return None
            except sb.Unavailable as e:
                res.fail("isolation_unavailable", str(e))
                return None
            env = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"} if self.name == "claude" else {}
            if self.name == "codex" and isolation is not None:  # the home its profile protects, not the pane's
                env["CODEX_HOME"] = str(sb.codex_home())
            replace_file(state_file, json.dumps(state).encode())  # before the launch: settle() can always attribute it
            terminal.tmux(sock, "respawn-pane", "-k", "-c", str(workdir), "-t", pane,
                          self._launch_cmd(argv, env, signal, state["launch"]))
            res.argv = [*argv[:-1], f"<prompt: {pfile}>"]
            res.env_keys = sorted(env)
        res.cwd, res.session_id = str(workdir), state["session"] or None
        res.stdout_path = str(signal)
        res.extra.update(controller="interactive", pane=pane, key=key)
        hinted, checked = False, time.monotonic()
        while True:
            for doc in _signal_lines(signal)[start:]:
                if doc.get("maestro_exited") == state["launch"]:
                    res.duration_s = round(time.monotonic() - t0, 3)
                    res.fail("aborted", f"the {self.name} app exited before finishing the turn")
                    replace_file(state_file, b"{}")
                    return None
                if not _finished(doc, self.name, state["session"], message):
                    continue
                if self.name == "claude":
                    res.duration_s = round(time.monotonic() - t0, 3)
                    return doc.get("last_assistant_message") or ""
                if doc.get("thread-id") and doc["thread-id"] != state["session"]:  # Codex
                    state = {**state, "session": doc["thread-id"]}
                    replace_file(state_file, json.dumps(state).encode())
                res.session_id = state["session"] or None
                res.duration_s = round(time.monotonic() - t0, 3)
                return doc.get("last-assistant-message") or ""
            if time.monotonic() - t0 >= timeout:
                res.duration_s = round(time.monotonic() - t0, 3)
                res.fail("timeout", f"no finished turn from the {self.name} app after {timeout:.0f}s "
                         "(the app is left open in its pane; the next call starts a fresh one)")
                # never continue this session: its late end of turn would complete the next call
                replace_file(state_file, b"{}")
                return None
            if time.monotonic() - checked >= SCREEN_CHECK_S:
                checked = time.monotonic()
                screen = terminal.tmux(sock, "capture-pane", "-p", "-t", pane, check=False)
                if line := limit_line(screen):  # the turn will not finish: fail now, not at the timeout
                    res.duration_s = round(time.monotonic() - t0, 3)
                    res.fail("aborted", f"the {self.name} app hit its usage limit: {line}")
                    replace_file(state_file, b"{}")
                    return None
                low = screen.lower()
                if not hinted and "trust" in low and any(w in low for w in ("folder", "project", "repository")):
                    parent = Path(os.path.realpath(sb.system_tmp())) / sb.STUDIO_PARENT
                    extra = (f". Each review has its own folder: to be asked only once, trust {parent} itself "
                             f"(cd {parent} && {self.name}, then answer)") \
                        if Path(os.path.realpath(workdir)).is_relative_to(parent) else ""
                    self.say(f"[maestro] the {self.name} pane asks whether you trust its folder: answer it there{extra}")
                    hinted = True
            time.sleep(POLL_S)

    # -- the adapter contract ----------------------------------------------------------------------
    def implement(self, worktree: Path, packet_dir: Path, role_cfg: dict, session: str | None = None, *,
                  prompt: str, out_dir: Path, job_id: str, budget: Budget,
                  attempt_id: str | None = None) -> InvocationResult:
        res = new_result(self.name, role_cfg, job_id, attempt_id, worktree)
        res.usage_reason = "interactive app: usage is not reported"
        # one conversation per (run, task): out_dir is .maestro/runs/<run>/lead/<task>/attempts
        key = f"lead:{Path(out_dir).parent}"
        text = self._turn(res, role_cfg, key, Path(worktree), prompt, out_dir, timeout_s(self.root))
        if text is not None:
            res.exit_code = 0
            res.payload = {"result": text}
        return res

    def review(self, packet_dir: Path, schema: Path, role_cfg: dict, budget: Budget, *, prompt: str,
               out_dir: Path, job_id: str, attempt_id: str | None = None,
               sandbox: sb.Spec | None = None) -> InvocationResult:
        res = new_result(self.name, role_cfg, job_id, attempt_id, packet_dir)
        res.usage_reason = "interactive app: usage is not reported"
        schema_text = Path(schema).read_text("utf-8")
        ask = (f"{prompt}\n\nYou cannot edit files here. When you are done, reply with ONLY one JSON object "
               f"that matches this JSON Schema (no other text):\n{schema_text}\n")
        key, timeout = f"review:{job_id}:{res.attempt_id}", timeout_s(self.root)
        t0 = time.monotonic()
        try:
            with self._pane_lock(t0 + timeout):  # no other job takes the pane before the follow-up
                self._review_turns(res, role_cfg, key, packet_dir, ask, schema, out_dir, timeout, sandbox)
        except TimeoutError as e:
            res.fail("timeout", str(e))
        res.duration_s = round(time.monotonic() - t0, 3)  # the whole review, measured once
        return res

    def _review_turns(self, res, role_cfg, key, packet_dir, ask, schema, out_dir, timeout, sandbox):
        text = self._turn(res, role_cfg, key, Path(packet_dir), ask, out_dir, timeout,
                          review=True, isolation=sandbox)
        if text is None:
            return res
        doc = last_json(text)
        if doc is None:  # one more turn in the same app (within the same deadline), then a plain failure
            left = timeout - (res.duration_s or 0)
            if left <= 0:
                return res.fail("timeout", f"no time left for a follow-up after {timeout:.0f}s")
            text = self._turn(res, role_cfg, key, Path(packet_dir),
                              "Your last reply was not a JSON object. Reply again with ONLY the JSON object that "
                              "matches the JSON Schema at the end of the file you were asked to read.",
                              out_dir, left, review=True, isolation=sandbox, continue_only=True)
            if text is None:
                return res
            doc = last_json(text)
            if doc is None:
                return res.fail("malformed_json", f"no JSON object in the reviewer's reply: {text[-300:]!r}")
        res.exit_code = 0
        return check_payload(res, doc, schema)


def adapter(root: Path, name: str) -> Interactive:
    return Interactive(root, name)
