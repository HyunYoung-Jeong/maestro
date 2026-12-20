"""Interactive controller (ADR-0014): leads run in a (stub) app inside a real tmux pane."""

import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
import subprocess
import uuid

import pytest

from maestro import terminal
from maestro.cli import main

from test_demo import needs_seatbelt, stub_clis  # noqa: F401  (fixture)

needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


@pytest.fixture
def sock():
    name = f"maestro-test-{uuid.uuid4().hex[:8]}"   # own server: never touches the user's sessions
    yield name
    subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True)


@needs_tmux
@needs_seatbelt
@pytest.mark.parametrize("execution,lead,tui", [("claude_lead", "claude", ""), ("codex_lead", "codex", ""),
                                                ("codex_lead", "codex", "paste")])
def test_interactive_lead_runs_in_its_pane_and_continues_the_session(tmp_path, capsys, stub_clis, sock,
                                                                     execution, lead, tui, monkeypatch):
    # tui "paste": the app takes the typed text and its Enter as a paste and waits for another Enter
    # (real codex-cli 0.177.4 did: the round-2 message sat in its input box until the timeout)
    monkeypatch.setenv("STUB_TUI", tui)
    d = tmp_path / "d"
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--execution", execution, "--dir", str(d)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["final_state"] == "done", json.dumps(out)[-1500:]
    assert [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []]
    studio = json.loads((d / ".maestro" / "studio.json").read_text())
    assert studio["socket"] == sock and set(studio["panes"]) == set(terminal.STUDIO_PANES)
    leads = [c for c in stub_clis() if c["name"] == lead and "-p" not in c["argv"] and c["argv"][:1] != ["exec"]]
    assert len(leads) == 1  # one app: round 2 (the F-01 fix) was typed into the same session
    with sqlite3.connect(d / ".maestro" / "state.sqlite3") as db:
        rows = [json.loads(r) for (r,) in db.execute("SELECT result FROM invocations WHERE method='implement' ORDER BY id")]
        reviews = [json.loads(r) for (r,) in db.execute("SELECT result FROM invocations WHERE method='review' ORDER BY id")]
    assert [r["extra"].get("continued", False) for r in rows] == [False, True]
    assert all(r["extra"]["controller"] == "interactive" and r["failure"] is None for r in rows + reviews)
    reviewer = "codex" if lead == "claude" else "claude"
    assert [r["adapter"] for r in reviews] == [reviewer, reviewer]
    assert all(r["extra"]["sandbox"] == "outer_seatbelt" and "maestro-studio" in r["cwd"] for r in reviews)


@needs_tmux
@needs_seatbelt
def test_a_chatty_reviewer_is_asked_once_more_for_json(tmp_path, capsys, stub_clis, sock, monkeypatch):
    monkeypatch.setenv("STUB_TUI", "chatty")
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--dir", str(tmp_path / "d")])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and [[f["id"] for f in r["findings"]] for r in out["rounds"]] == [["F-01"], []], out


@needs_tmux
def test_an_app_that_exits_fails_the_turn_instead_of_hanging(tmp_path, capsys, stub_clis, sock, monkeypatch):
    monkeypatch.setenv("STUB_TUI", "exit")
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--dir", str(tmp_path / "d")])
    out = json.loads(capsys.readouterr().out)
    assert rc != 0 and out.get("final_state") != "done"
    assert out["outcome"]["failure"] == "aborted"  # the app's exit ended the wait at once


@needs_tmux
def test_studio_is_reused_and_drive_is_typed_into_the_console(tmp_path, sock, monkeypatch, capsys):
    root = tmp_path / "p"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", "/nonexistent-bin:" + "/usr/bin:/bin:" + str(Path(shutil.which("tmux")).parent))
    assert main(["start", "--studio", "--socket", sock, "--no-attach"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["created"] and first["window"] == "studio" and set(first["panes"]) == set(terminal.STUDIO_PANES)
    assert main(["start", "--studio", "--socket", sock, "--no-attach", "--drive", "r-0123456789ab"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert not second["created"] and second["panes"] == first["panes"]
    time.sleep(0.5)
    console = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", first["panes"]["console"]],
                             capture_output=True, text=True).stdout
    assert "./dev/flow drive r-0123456789ab" in console
    conductor = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", first["panes"]["conductor"]],
                               capture_output=True, text=True).stdout
    assert "agy is not installed" in conductor  # no agy on this PATH: the pane says so, nothing is started
    assert main(["start", "--studio", "--socket", sock, "--no-attach", "--drive", "nope"]) != 0
    capsys.readouterr()
    subprocess.run(["tmux", "-L", sock, "send-keys", "-t", first["panes"]["console"], "sleep 30", "Enter"])
    time.sleep(0.5)  # F-22: a command still running in the console gets nothing typed into it
    screen = lambda: subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", first["panes"]["console"]],
                                    capture_output=True, text=True).stdout
    before = screen()
    assert main(["start", "--studio", "--socket", sock, "--no-attach", "--drive", "r-0123456789ab"]) != 0
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "console_busy"
    time.sleep(0.5)
    assert screen() == before


def test_last_json_takes_the_object_the_reply_ends_with():
    from maestro.adapters.interactive import last_json
    final = {"findings": []}
    example = '```json\n{"findings": [{"id": "EXAMPLE"}]}\n```'
    assert last_json(f"For example:\n{example}\nMy verdict:\n{json.dumps(final)}") == final
    assert last_json(f"Verdict:\n```json\n{json.dumps(final)}\n```") == final
    assert last_json(json.dumps(final)) == final
    assert last_json(f"{example}\nso it looks fine to me.") is None  # not ending with JSON: asked again


def test_interactive_timeout_must_be_finite(tmp_path, monkeypatch):
    from maestro import MaestroError, reviews
    from maestro.adapters import interactive
    for bad in (float("inf"), 0, -1, True, "60"):
        monkeypatch.setattr(reviews, "config", lambda root, b=bad: {"review": {"interactive_timeout_seconds": b}})
        with pytest.raises(MaestroError):
            interactive.timeout_s(tmp_path)


def test_a_recorded_app_from_another_studio_is_not_continued(tmp_path, monkeypatch):
    from maestro.adapters import interactive
    it = interactive.Interactive(tmp_path, "claude")
    studio = {"socket": None, "session": "s", "panes": {"claude": "%1"}}
    state = {"launch": "abc123", "socket": None, "tmux_session": "s", "pane": "%1"}
    monkeypatch.setattr(terminal, "tmux", lambda *a, **k: "env claude ...; printf abc123 >> signal")
    assert it._alive(state, studio, [])
    assert not it._alive(state, studio, [{"maestro_exited": "abc123"}])
    assert not it._alive({**state, "tmux_session": "old"}, studio, [])        # studio recreated
    monkeypatch.setattr(terminal, "tmux", lambda *a, **k: "/bin/zsh")          # pane respawned since
    assert not it._alive(state, studio, [])


def test_a_busy_pane_fails_the_call_at_its_deadline(tmp_path, monkeypatch):
    import fcntl
    from maestro.adapters import interactive
    from maestro.adapters.base import new_result
    monkeypatch.setattr(interactive, "POLL_S", 0.05)
    lock = tmp_path / ".maestro" / "studio" / "claude.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # another job holds the pane
        it = interactive.Interactive(tmp_path, "claude")
        res = new_result("claude", {"role": "claude_lead"}, "job", None, tmp_path)
        t0 = time.monotonic()
        assert it._turn(res, {}, "k", tmp_path, "do it", tmp_path / "attempts", 0.3) is None
    assert res.failure == "timeout" and "busy" in res.failure_detail and time.monotonic() - t0 < 2


def test_modal_detection():
    from maestro.adapters.interactive import modal
    assert modal("output\nSwitch to gpt-6-luna?\n› 1. Switch\n  2. Keep current model\n  enter select · esc back\n")
    assert modal(" Trust this repository?\n ❯ No, exit\n   Yes, I trust this repository\n enter to confirm · esc to cancel")
    assert modal("  Update available · 0.177.4 → 0.179.0\n› 1. Update now\n  2. Skip\n  enter continue · esc skip")
    assert not modal("⏺ I added longest_word.\n❯ \n  ⏵⏵ accept edits on (shift+tab to cycle)")
    assert not modal("enter select · esc back\n" + "ready\n" * 10)  # scrolled away: only the last lines count


@needs_tmux
@needs_seatbelt
def test_a_menu_in_the_app_holds_the_typed_follow_up_until_answered(tmp_path, capsys, stub_clis, sock, monkeypatch):
    import threading
    monkeypatch.setenv("STUB_TUI", "modal")
    d = tmp_path / "d"
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("rc", main(
        ["demo", "--real", "--interactive", "--socket", sock, "--execution", "codex_lead", "--dir", str(d)])))
    t.start()
    menu = None
    for _ in range(120):  # the human sees the menu after round 1 and answers "2"
        time.sleep(0.5)
        studio = d / ".maestro" / "studio.json"
        if studio.exists():
            pane = json.loads(studio.read_text())["panes"]["codex"]
            screen = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-t", pane],
                                    capture_output=True, text=True).stdout
            if "enter select" in screen:
                menu = pane
                break
    err = out_text = ""
    for _ in range(240):  # the review and round 2 come meanwhile: answer only once the follow-up is waiting
        cap = capsys.readouterr()
        err, out_text = err + cap.err, out_text + cap.out
        if "shows a menu" in err:
            break
        time.sleep(0.25)
    if menu:
        subprocess.run(["tmux", "-L", sock, "send-keys", "-t", menu, "2", "Enter"])
    t.join(120)
    assert menu and not t.is_alive()
    cap = capsys.readouterr()
    err, out_text = err + cap.err, out_text + cap.out
    assert "shows a menu" in err  # the human was told
    log = json.loads(out_text.strip().splitlines()[-1])
    assert out["rc"] == 0 and log["final_state"] == "done", log
    assert (tmp_path / "calls.jsonl.menu").read_text() == "2"  # the menu got the human's answer, not the prompt


def test_the_studio_starts_the_apps_idle_so_trust_is_asked_up_front(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda n: f"/bin/{n}")
    claude, codex = terminal.app_command("claude"), terminal.app_command("codex")
    assert claude.endswith("&& claude --setting-sources project --strict-mcp-config --disable-slash-commands")
    assert codex.endswith("&& codex") and "trust" in codex
    monkeypatch.setattr(shutil, "which", lambda n: None)
    assert "not installed" in terminal.app_command("claude")


@needs_tmux
@needs_seatbelt
def test_interactive_parallel_mode_shares_the_provider_panes(tmp_path, capsys, stub_clis, sock, monkeypatch):
    """T-1 (Claude) and T-2 (Codex) lead in their panes, then review each other's task in the same panes:
    a review replaces the pane's lead app (the pane lock keeps turns whole), and the run still finishes."""
    from maestro import reviews, store
    # the stub lead needs a 2nd round (7 calls, as test_p9_drive's headless mode C); workers in-process for the cap
    monkeypatch.setattr(reviews, "real_cap", lambda conn, root, run_id: 7)
    monkeypatch.setattr(reviews, "spawn", lambda root, conn, run_id, job_id: reviews.run_job(
        root, store.connect(root / ".maestro"), run_id, job_id))
    d = tmp_path / "d"
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--execution", "parallel", "--dir", str(d)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["final_state"] == "done", json.dumps(out)[-1500:]
    with sqlite3.connect(d / ".maestro" / "state.sqlite3") as db:
        rows = [json.loads(r) for (r,) in db.execute("SELECT result FROM invocations ORDER BY id")]
    assert rows and all(r["failure"] is None and r["extra"]["controller"] == "interactive" for r in rows)
    assert {r["adapter"] for r in rows} == {"claude", "codex"}
    assert [[(f["scope_id"], f["id"]) for f in r["findings"]] for r in out["rounds"]] == [[("T-1", "F-01")], []]
    leads = [r for r in rows if r["role"].endswith("_lead")]
    pairs = [(r["role"], r["extra"].get("continued", False)) for r in leads]
    # both first lead calls start at once (P1-1), so their order varies; then T-1's fix
    assert sorted(pairs[:2]) == [("claude_lead", False), ("codex_lead", False)] and pairs[2:] == [("claude_lead", False)]
    # T-1's fix round could not continue its Claude session: Claude's review of T-2 had replaced it in the pane


def test_a_usage_limit_in_the_pane_is_spotted():
    from maestro.adapters.interactive import limit_line
    screen = ("› Read the file /x/prompt.txt and do exactly what it says. [maestro:A-1:0]\n"
              "■ You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or "
              "try again at 7:07\nPM.\n  Switch to gpt-6-luna for lower credit usage?\n  enter select · esc back")
    assert limit_line(screen).startswith("■ You’ve hit your usage limit")
    assert limit_line("⏺ edited calc/stats.py\n❯ ") is None


@needs_tmux
@needs_seatbelt
def test_a_reviewer_out_of_credits_fails_fast_instead_of_waiting_for_the_timeout(tmp_path, capsys, stub_clis, sock,
                                                                                 monkeypatch):
    monkeypatch.setenv("STUB_TUI", "limit")
    t0 = time.monotonic()
    rc = main(["demo", "--real", "--interactive", "--socket", sock, "--dir", str(tmp_path / "d")])
    out = json.loads(capsys.readouterr().out)
    assert rc != 0 and out["final_state"] != "done"
    assert time.monotonic() - t0 < 60  # the interactive timeout is 1800 s
    with sqlite3.connect(tmp_path / "d" / ".maestro" / "state.sqlite3") as db:
        (r,) = db.execute("SELECT result FROM invocations WHERE method='review'").fetchone()
    r = json.loads(r)
    assert r["failure"] == "aborted" and "usage limit" in r["failure_detail"]


def test_screen_checks_ignore_code_and_prose_that_mention_the_words():
    from maestro.adapters.interactive import modal
    from maestro.adapters.interactive import limit_line
    code = ('⏺ Reading src/maestro/adapters/interactive.py\n  LIMIT_MARKS = ("hit your usage limit",)\n'
            "  # checks 'enter to confirm' in footer\n  Working on the fix...\n")
    assert limit_line(code) is None and not modal(code)
    assert not modal("⏺ The menu says enter select · esc back when it opens.\n❯ ")


def test_a_menu_left_by_an_exited_app_does_not_hold_the_next_message(tmp_path, monkeypatch):
    from maestro.adapters import interactive
    signal = tmp_path / "stdout"
    signal.write_text(json.dumps({"maestro_exited": "L1"}) + "\n")
    monkeypatch.setattr(interactive.terminal, "tmux", lambda *a, **k: "  enter select · esc back\n[maestro] ended\n$")
    it = interactive.Interactive(tmp_path, "codex")
    t0 = time.monotonic()
    assert it._wait_for_input(None, "%1", t0, 30, signal, "L1") == "exited"
    assert time.monotonic() - t0 < 5


def test_restart_settles_an_interactive_attempt_and_stops_its_app(tmp_path, monkeypatch):
    from maestro.adapters import interactive
    attempt = tmp_path / "attempts" / "A-1"
    attempt.mkdir(parents=True)
    (attempt / interactive.CONTROLLER_FILE).write_text("interactive")
    state_dir = tmp_path / ".maestro" / "studio"
    state_dir.mkdir(parents=True)
    (state_dir / "codex.json").write_text(json.dumps({"signal": str(attempt / "stdout"), "launch": "L1",
                                                      "pane": "%3", "socket": None}))
    (state_dir / "claude.json").write_text(json.dumps({"signal": "/elsewhere/stdout", "launch": "L2", "pane": "%1"}))
    calls = []
    monkeypatch.setattr(interactive.terminal, "tmux",
                        lambda sock, *a, **k: calls.append(a) or ("... L1 ..." if a[0] == "display-message" else ""))
    assert interactive.is_interactive_attempt(attempt)
    interactive.settle(tmp_path, attempt)
    assert json.loads((state_dir / "codex.json").read_text()) == {}
    assert json.loads((state_dir / "claude.json").read_text())["launch"] == "L2"  # another call's app: untouched
    assert ("respawn-pane", "-k", "-t", "%3", 'exec "${SHELL:-/bin/sh}"') in calls


def test_an_app_that_exits_while_its_menu_clears_gets_no_keys(tmp_path, monkeypatch):
    from maestro.adapters import interactive
    it = interactive.Interactive(tmp_path, "codex")
    signal = tmp_path / "stdout"
    signal.write_text("")
    state_dir = tmp_path / ".maestro" / "studio"
    state_dir.mkdir(parents=True)
    (state_dir / "codex.json").write_text(json.dumps({"key": "k", "launch": "L1", "signal": str(signal), "pane": "%3",
                                                      "socket": None, "tmux_session": "s", "session": ""}))
    monkeypatch.setattr(it, "_studio", lambda: {"panes": {"codex": "%3"}, "socket": None, "session": "s"})
    monkeypatch.setattr(it, "_alive", lambda *a: True)

    def wait(*a):  # the menu clears, but the app had exited
        signal.write_text(json.dumps({"maestro_exited": "L1"}) + "\n")
        return "ok"
    monkeypatch.setattr(it, "_wait_for_input", wait)
    sent = []
    monkeypatch.setattr(interactive.terminal, "tmux", lambda sock, *a, **k: sent.append(a) or "")
    from maestro.adapters.base import new_result
    res = new_result("codex", {"model_id": "m"}, "j", "A-1", tmp_path)
    out = it._locked_turn(res, {}, "k", tmp_path, tmp_path, tmp_path / "p", "msg", 30, time.monotonic(),
                          False, None, False)
    assert out is None and res.failure == "aborted" and not [a for a in sent if a[0] == "send-keys"]


def test_restart_does_not_touch_a_pane_another_call_holds(tmp_path, monkeypatch):
    from maestro import MaestroError
    from maestro.adapters import interactive
    attempt = tmp_path / "attempts" / "A-1"
    attempt.mkdir(parents=True)
    state_dir = tmp_path / ".maestro" / "studio"
    state_dir.mkdir(parents=True)
    (state_dir / "codex.json").write_text(json.dumps({"signal": str(attempt / "stdout"), "launch": "L1", "pane": "%3"}))
    monkeypatch.setattr(interactive, "SETTLE_LOCK_S", 0.3)
    monkeypatch.setattr(interactive.terminal, "tmux", lambda *a, **k: pytest.fail("touched a busy pane"))
    holder = subprocess.Popen([sys.executable, "-c", f"""
import fcntl, time
f = open({str(state_dir / 'codex.lock')!r}, 'w'); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)"""],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(MaestroError) as e:
            interactive.settle(tmp_path, attempt)
        assert e.value.code == "attempt_state_unknown"
        assert json.loads((state_dir / "codex.json").read_text())["launch"] == "L1"  # left for the retry
    finally:
        holder.kill()


@pytest.mark.parametrize("error, settled", [("can't find pane: %3", True), ("server exited unexpectedly", False)])
def test_restart_clears_state_only_when_the_app_is_known_to_be_gone(tmp_path, monkeypatch, error, settled):
    from maestro import MaestroError
    from maestro.adapters import interactive
    attempt = tmp_path / "attempts" / "A-1"
    attempt.mkdir(parents=True)
    state_dir = tmp_path / ".maestro" / "studio"
    state_dir.mkdir(parents=True)
    (state_dir / "codex.json").write_text(json.dumps({"signal": str(attempt / "stdout"), "launch": "L1", "pane": "%3"}))

    def tmux(*a, **k):
        raise MaestroError(f"tmux display-message failed: {error}", code="tmux_error")
    monkeypatch.setattr(interactive.terminal, "tmux", tmux)
    if settled:
        interactive.settle(tmp_path, attempt)
        assert json.loads((state_dir / "codex.json").read_text()) == {}
    else:
        with pytest.raises(MaestroError) as e:
            interactive.settle(tmp_path, attempt)
        assert e.value.code == "attempt_state_unknown"
        assert json.loads((state_dir / "codex.json").read_text())["launch"] == "L1"


def test_login_and_versioned_shell_names_count_as_an_idle_console():  # Codex review of F-22
    assert all(terminal._is_shell(n) for n in ("zsh", "-zsh", "zsh-5.9", "-fish", "bash"))
    assert not any(terminal._is_shell(n) for n in ("python3", "maestro", "sleep", ""))


def test_a_second_enter_goes_only_to_a_message_still_in_the_input_box():  # Codex review of the submit fix
    from maestro.adapters.interactive import unsent
    m = "[maestro:A-1:1]"
    stuck = f"> Read the file /x/prompt.txt and do exactly what it says. {m}\n  model low · /w\n  2 warnings\n"
    assert unsent(stuck, m)
    assert not unsent(stuck + "• Working (3s • esc to interrupt)\n", m)              # the turn runs
    draft = f"> Read the file /x and do it. {m}\n• done\n> my own half-typed text\n  model low\n  warnings\n"
    assert not unsent(draft, m)                                                     # history, not the input box
    menu = stuck + "Switch to a cheaper model?\n> 1. Switch\n  enter select · esc back\n"
    assert not unsent(menu, m)                                                      # never answer a menu
    assert not unsent("■ You’ve hit your usage limit. Try again at 7:07 PM.\n" + stuck, m)


# -- submit guard (S1-S4): a virtual clock and a fake pane; no real keys ----------------------------------
class _Clock:
    def __init__(self):
        self.t, self.events = 0.0, []  # (time, fn)

    def monotonic(self):
        return self.t

    def at(self, t, fn):
        self.events.append((t, fn))

    def sleep(self, s):
        end = self.t + s
        while (due := sorted((e for e in self.events if e[0] <= end), key=lambda e: e[0])):
            self.events.remove(due[0])
            self.t = max(self.t, due[0][0])
            due[0][1]()
        self.t = end


class _Pane:
    """An app in a pane: an input box under its history. `newline_first`: the first Enter is taken as a
    new line (a paste). `delay`: a submitted message shows as running only after that many seconds."""

    def __init__(self, clock, width=200, newline_first=False, delay=0.0, footer=("? for shortcuts",), borders=True):
        self.clock, self.width, self.newline_first, self.delay = clock, width, newline_first, delay
        self.borders = borders  # Claude's box; without: Codex's bare "›" line
        self.footer, self.history, self.box = list(footer), [], ""
        self.menu = self.running = self.exited = self.done = False
        self.calls, self.works = [], []

    def tmux(self, sock, *a, **k):
        self.calls.append((self.clock.t, a))
        if a[0] == "send-keys" and "-l" in a:
            self.box += a[-1]
        elif a[0] == "send-keys" and a[-1] == "Enter":
            self._enter()
        elif a[0] == "capture-pane":
            return self.screen()
        elif a[0] == "display-message":
            return "codex ... L1"
        return ""

    def _enter(self):
        if self.menu or not self.box:
            return
        if self.newline_first:
            self.newline_first = False
            return
        text, self.box = self.box, ""
        self.works.append(text)

        def show():
            self.history.append("> " + text)
            self.running = True
        self.clock.at(self.clock.t + self.delay, show) if self.delay else show()

    def enters(self):
        return [t for t, a in self.calls if a[0] == "send-keys" and a[-1] == "Enter"]

    def screen(self):
        w = self.width - 4
        box = [self.box[i:i + w] for i in range(0, len(self.box), w)] or [""]
        rule = "─" * (self.width - 2)
        rows = [f"{'> ' if i == 0 else '  '}{c}" for i, c in enumerate(box)]
        rows = [f"╭{rule}╮", *(f"│ {r} │" for r in rows), f"╰{rule}╯"] if self.borders else rows
        lines = [*self.history, *(["• Working (3s • esc to interrupt)"] if self.running else []), *rows]
        if self.menu:
            lines += ["Switch to a cheaper model?", "> 1. Switch", "  enter select · esc back"]
        return "\n".join(lines + self.footer) + "\n"


MSG = "Read the file /x/prompt.txt.1 and do exactly what it says. [maestro:A-1:1]"


def _run_submit(monkeypatch, pane, clock, deadline=30.0, msg=MSG):
    from maestro.adapters import interactive
    monkeypatch.setattr(interactive, "time", clock)
    monkeypatch.setattr(interactive.terminal, "tmux", pane.tmux)
    said = []
    interactive._submit(None, "%1", msg, msg.rsplit(" ", 1)[-1], deadline, lambda: pane.exited,
                        lambda: pane.done, said.append)
    return said


def test_s1_a_running_app_takes_the_first_submit_after_the_paste_pause(monkeypatch):
    from maestro.adapters import interactive
    clock = _Clock()
    pane = _Pane(clock)
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 1 and pane.works == [MSG] and not said
    typed = next(t for t, a in pane.calls if "-l" in a)
    assert interactive.SUBMIT_PAUSE_S > 0 and pane.enters()[0] - typed >= interactive.SUBMIT_PAUSE_S  # paste fix


def test_s2_an_enter_taken_as_a_new_line_is_retried_once_then_stops(monkeypatch):
    clock = _Clock()
    pane = _Pane(clock, newline_first=True)
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 2 and pane.works == [MSG] and not said


@pytest.mark.parametrize("change", ["deadline", "exit", "menu"])
def test_s3_a_change_before_the_first_enter_stops_every_key(monkeypatch, change):
    clock = _Clock()
    pane = _Pane(clock)
    deadline = 30.0
    if change == "deadline":
        deadline = 0.25
    elif change == "exit":
        clock.at(0.25, lambda: setattr(pane, "exited", True))
    else:
        clock.at(0.25, lambda: setattr(pane, "menu", True))
    said = _run_submit(monkeypatch, pane, clock, deadline)
    assert pane.enters() == [] and pane.works == []
    if change == "menu":  # it waited to the deadline, told the human once, and chose nothing
        assert clock.t >= deadline and len(said) == 1 and "menu" in said[0]
        assert not [a for _, a in pane.calls if a[0] == "send-keys" and "-l" not in a]


def test_s3_a_menu_the_human_dismisses_lets_the_waiting_message_go_once(monkeypatch):
    clock = _Clock()
    pane = _Pane(clock)
    clock.at(0.25, lambda: setattr(pane, "menu", True))
    clock.at(5.0, lambda: setattr(pane, "menu", False))
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 1 and pane.enters()[0] >= 5.0 and pane.works == [MSG] and len(said) == 1


def test_s4_after_this_requests_done_signal_no_key_reaches_the_humans_draft(monkeypatch):
    clock = _Clock()
    pane = _Pane(clock, footer=(), borders=False)  # the tail: old message, completion line, the human's draft

    def finish():  # the turn ends at once; the human starts typing their own next message
        pane.running, pane.done = False, True
        pane.history.append("• Done.")
        pane.box = "my own next question"
    clock.at(0.6, finish)
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 1 and pane.works == [MSG] and pane.box == "my own next question" and not said


def test_s4_without_a_done_signal_a_draft_under_the_old_message_is_ambiguous(monkeypatch):
    clock = _Clock()
    pane = _Pane(clock, footer=(), borders=False)

    def finish():
        pane.running = False
        pane.history.append("• Done.")
        pane.box = "my own next question"
    clock.at(0.6, finish)
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 1 and pane.box == "my own next question"
    assert len(said) == 1 and "could not prove" in said[0]


@pytest.mark.parametrize("width", [24, 40])
def test_a_long_message_wrapped_in_a_narrow_pane_is_still_recognized(monkeypatch, width):
    clock = _Clock()
    pane = _Pane(clock, width=width, newline_first=True)
    long = "Read the file /a/very/long/path/to/the/attempt/dir/prompt.txt.3 and do exactly what it says. " \
           "[maestro:A-20261220-123456-abcdef:3]"
    said = _run_submit(monkeypatch, pane, clock, msg=long)
    assert len(pane.enters()) == 2 and pane.works == [long] and not said


def test_a_delayed_response_gets_no_extra_enter_once_it_shows(monkeypatch):
    clock = _Clock()
    pane = _Pane(clock, delay=0.7)  # taken at once, drawn as running 0.7 s later (before the 1 s re-check)
    said = _run_submit(monkeypatch, pane, clock)
    assert len(pane.enters()) == 1 and pane.works == [MSG] and not said


def test_text_typed_after_the_marker_is_not_the_message_in_the_box():
    from maestro.adapters.interactive import unsent
    m = "[maestro:A-1:1]"
    assert unsent(f"│ > do it. {m}   │\n╰────╯\n? for shortcuts\n", m)
    assert not unsent(f"│ > do it. {m} and more │\n╰────╯\n", m)
    assert not unsent(f"> do it. {m}\n• Done.\n> draft\n", m)
    assert not unsent("│ > nothing typed │\n", m)


def test_the_turn_waits_for_this_requests_signal_not_a_title_turn(tmp_path, monkeypatch):
    """S4 through the real caller: the done callback reads this request's signal (a Codex title turn
    that quotes the message does not count) and stops the retries."""
    from maestro.adapters import interactive
    from maestro.adapters.base import new_result
    clock = _Clock()
    pane = _Pane(clock, footer=())
    it = interactive.Interactive(tmp_path, "codex", out=lambda m: None)
    signal = tmp_path / "stdout"
    signal.write_text(json.dumps({"type": "agent-turn-complete", "input-messages": ["old"]}) + "\n")
    state_dir = tmp_path / ".maestro" / "studio"
    state_dir.mkdir(parents=True)
    (state_dir / "codex.json").write_text(json.dumps({"key": "k", "launch": "L1", "signal": str(signal), "pane": "%3",
                                                      "socket": None, "tmux_session": "s", "session": "T"}))
    monkeypatch.setattr(it, "_studio", lambda: {"panes": {"codex": "%3"}, "socket": None, "session": "s"})
    monkeypatch.setattr(interactive, "time", clock)
    monkeypatch.setattr(interactive.terminal, "tmux", pane.tmux)
    done = []

    def finish():  # a title turn quoting the message, then this message's own turn; the screen keeps it
        with open(signal, "a") as f:
            f.write(json.dumps({"type": "agent-turn-complete", "input-messages": [f"Title for: {MSG}"]}) + "\n")
            f.write(json.dumps({"type": "agent-turn-complete", "input-messages": [MSG],
                                "last-assistant-message": "fixed"}) + "\n")
        pane.running, pane.box = False, MSG  # a screen that would otherwise look unsent
        done.append(clock.t)
    clock.at(0.6, finish)
    assert interactive._finished({"type": "agent-turn-complete", "input-messages": [f"Title for: {MSG}"]},
                                 "codex", "T", MSG) is False
    res = new_result("codex", {"model_id": "m"}, "j", "A-1", tmp_path)
    out = it._locked_turn(res, {}, "k", tmp_path, tmp_path, tmp_path / "p", MSG, 30, clock.t, False, None, False)
    assert out == "fixed" and res.failure is None and done
    assert len(pane.enters()) == 1 and pane.works == [MSG]


def test_the_claude_reviewers_prompt_copy_is_traced_in_the_result(tmp_path, monkeypatch):
    import hashlib
    from maestro.adapters import interactive
    from maestro.adapters.base import new_result
    it = interactive.Interactive(tmp_path, "claude")
    monkeypatch.setattr(it, "_locked_turn", lambda *a: "{}")
    packet = tmp_path / "packet"
    packet.mkdir()
    res = new_result("claude", {"model_id": "m"}, "j", "A-1", packet)
    it._turn(res, {}, "review:j", packet, "review this", tmp_path / "attempts", 30, review=True)
    copy = res.extra["prompt_copy"]
    assert Path(copy["path"]).read_text() == "review this" and Path(copy["path"]).parent == packet
    assert copy["source"] == str(tmp_path / "attempts" / "A-1" / "prompt.txt")
    assert copy["sha256"] == hashlib.sha256(b"review this").hexdigest()
