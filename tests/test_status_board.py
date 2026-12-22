"""ADR-0028: `status RUN --watch`, the pane `start --run` opens: live, readable, read-only."""

import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from maestro import live, reviews, store
from maestro.cli import main

from acceptance import answer, ask, drive, single
from test_review_loop import FINDING, V1, V2

LEAD = {"claude_lead": {"write": {"src/resume.py": V2}}}


def once(repo, run_id):
    repo._capsys.readouterr()
    assert main(["status", run_id, "--watch", "--once"]) == 0
    return repo._capsys.readouterr().out


def dump(repo):
    """Every row of the state DB: a read-only view leaves it as it was."""
    with sqlite3.connect(repo.root / ".maestro" / "state.sqlite3") as c:
        return list(c.iterdump())


def test_the_board_shows_state_and_open_questions_and_changes_with_them(repo):
    run_id, conn = single(repo, LEAD)
    assert "시작 대기 (specified)" in once(repo, run_id) and "미응답 질문: 없음" in once(repo, run_id)
    qid = ask(repo, conn, run_id, "어느 형식으로 저장할까요?", options=[{"label": "JSON"}, {"label": "CSV"}])["question_id"]
    text = once(repo, run_id)
    assert "미응답 질문: 1" in text and qid in text and "어느 형식으로 저장할까요?" in text
    assert "[A] JSON" in text and "[B] CSV" in text and f"T-1 ({qid})" in text
    answer(repo, conn, run_id, qid, {"choice": "A"})
    assert "미응답 질문: 없음" in once(repo, run_id)
    assert drive(repo, run_id)["state"] == "done"
    text = once(repo, run_id)
    assert "완료 (done)" in text and "리뷰: 1/2회차" in text and "지적 0건" in text and "drive" not in text


def test_a_parked_run_says_why_and_what_to_run(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": V1}}, "codex_reviewer": {"findings": [FINDING]}},
                          budget={"max_review_rounds": 1, "max_review_calls": 1})
    out = drive(repo, run_id)
    text = once(repo, run_id)
    assert "결정 필요 (needs_decision)" in text and "멈춘 이유: 리뷰 예산" in text and "지적 1건" in text
    assert f"다음 명령: {out['next_command']}" in text and out["outcome"]["question_id"] in text


def test_viewing_changes_nothing_not_even_a_dead_worker(repo, monkeypatch):
    monkeypatch.setattr(reviews, "spawn", lambda *a: 0)
    run_id, conn = single(repo, LEAD)
    reviews.lead_implement(repo.root, conn, run_id, "T-1")
    job = reviews.request_review(repo.root, conn, run_id)["job_id"]
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    conn.execute("UPDATE review_jobs SET state='running', pid=? WHERE job_id=?", (gone.pid, job))
    before, files = dump(repo), sorted(map(str, (repo.root / ".maestro" / "runs").rglob("*")))
    assert "작업 프로세스가 없음" in once(repo, run_id) and once(repo, run_id) == once(repo, run_id)
    assert dump(repo) == before and sorted(map(str, (repo.root / ".maestro" / "runs").rglob("*"))) == files
    assert repo.flow("status", run_id)["state"] == "interrupted"   # the JSON command still reconciles, as before


def test_it_follows_until_the_run_ends_and_redraws_only_on_a_change(repo):
    run_id, conn = single(repo, LEAD)
    t = threading.Thread(target=lambda: live.follow_board(repo.root, store.connect(repo.root / ".maestro"), run_id,
                                                          poll_s=0.05))
    t.start()
    time.sleep(0.5)                                          # many polls, nothing changed
    qid = ask(repo, conn, run_id, "계속할까요?")["question_id"]
    time.sleep(0.3)
    answer(repo, conn, run_id, qid, {"answer": "네"})
    with store.tx(conn):
        store.apply_transition(conn, run_id, "cancel", {})
    t.join(10)
    out = repo._capsys.readouterr().out
    assert not t.is_alive() and "계속할까요?" in out and out.rstrip().splitlines()[-1] == "미응답 질문: 없음"
    assert 3 <= out.count(f"{run_id} · ") <= 5 and "취소됨 (cancelled)" in out


def test_untrusted_text_cannot_drive_the_terminal_or_leak_a_secret(repo):
    run_id, conn = single(repo, LEAD)
    ask(repo, conn, run_id, "색\x1b[31m빨강 xoxb-" + "1234567890abcdef\n" + "\n".join(f"줄 {i}" for i in range(20)))
    text = once(repo, run_id)
    assert "\x1b" not in text and "xoxb-" not in text and "[REDACTED]" in text and "줄 19" not in text and "…" in text


def test_the_json_commands_keep_their_contract(repo):
    run_id, conn = single(repo, LEAD)
    ask(repo, conn, run_id, "계속할까요?")
    assert {"run_id", "state", "next_command", "review_jobs", "open_questions", "waiting_tasks", "parallel",
            "artifacts"} <= set(repo.flow("status", run_id))
    assert [q["text"] for q in repo.flow("questions", run_id)["questions"]] == ["계속할까요?"]
    assert repo.flow("status", run_id, "--once")["error"]["code"] == "invalid_input"
    assert repo.flow("status", "r-000000000000", "--watch")["error"]["code"] == "unknown_run"


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_the_real_pane_refreshes_by_itself_and_reattaching_starts_nothing(repo):
    run_id, conn = single(repo, LEAD)
    flow = repo.write("dev/flow", f"#!/bin/sh\nexec {sys.executable} -c 'import sys; from maestro.cli import main; "
                                  "sys.exit(main(sys.argv[1:]))' \"$@\"\n")
    flow.chmod(0o755)
    sock = f"maestro-test-{uuid.uuid4().hex[:8]}"             # own server: never touches the user's sessions
    tmux = lambda *a: subprocess.run(["tmux", "-L", sock, *a], capture_output=True, text=True).stdout  # noqa: E731

    def shows(pane, text):
        until = time.monotonic() + 30
        while time.monotonic() < until:
            if text in tmux("capture-pane", "-p", "-t", pane):
                return True
            time.sleep(0.2)
        return False
    try:
        first = repo.flow("start", "--socket", sock, "--no-attach", "--run", run_id)
        [pane] = [c[c.index("-t") + 1] for c in first["commands"] if c[-2].endswith("--watch")]
        assert shows(pane, "specified")
        ask(repo, conn, run_id, "PANE-QUESTION")
        assert shows(pane, "PANE-QUESTION")                   # asked after the pane opened
        before = dump(repo)
        again = repo.flow("start", "--socket", sock, "--no-attach", "--run", run_id)
        assert [c[3] for c in again["commands"]] == ["list-windows", "select-window"]
        time.sleep(1.5)
        assert dump(repo) == before
        assert {r[0] for r in conn.execute("SELECT method FROM invocations")} == {"classify"}   # the question's own
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


@pytest.mark.parametrize("cmd", [("status", "r-000000000000", "--watch", "--once"), ("status", "r-000000000000", "--watch"),
                                 ("tail", "r-000000000000", "--adapter", "claude", "--once"),
                                 ("watch", "r-000000000000", "--once")])
def test_a_view_creates_nothing_in_a_project_without_state(repo, cmd):
    """The CLI views read the state DB of a project; one that was never used has none, and still has none after."""
    state_dir = repo.root / ".maestro"
    shutil.rmtree(state_dir, ignore_errors=True)
    repo._capsys.readouterr()
    assert main(list(cmd)) != 0
    assert "no_state" in repo._capsys.readouterr().out and not state_dir.exists()


def test_viewing_leaves_the_state_file_byte_for_byte(repo):
    run_id, conn = single(repo, LEAD, check=[sys.executable, "-c", "pass"])
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    db = repo.root / ".maestro" / "state.sqlite3"
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    once(repo, run_id)
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    ro = store.connect_readonly(repo.root / ".maestro")
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM runs")


def test_a_view_does_not_upgrade_an_older_state(repo):
    run_id, conn = single(repo, LEAD)
    conn.execute("PRAGMA user_version=3")
    conn.close()
    repo._capsys.readouterr()
    assert main(["status", run_id, "--watch", "--once"]) != 0
    assert "schema_outdated" in repo._capsys.readouterr().out
