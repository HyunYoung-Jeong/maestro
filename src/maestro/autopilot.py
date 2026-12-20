"""Unattended continuation (P0-2): a person's decision, from Slack or the terminal, carries on the run with
no further terminal action.

- Every applied decision (questions._record_decision, reviews.decide_run) inserts a continuation row in
  the SAME transaction: an approval and the follow-up it owes are durable together. A crash right after
  the approval loses nothing; a redelivered or concurrent duplicate answer adds no row (one per decision).
- `tick()` (called by the Slack service loop, `maestro autopilot`, and usable from any scheduler) asks the
  checkpoint question of every parked run, then starts one detached `drive` per run that has pending
  continuations and is runnable. It never competes with a running drive: `drive.lock` (one drive per
  run) is checked first, and the drive process itself takes it.
- The drive process (`_autodrive RUN`) adopts every pending continuation of its run, reports "work
  resumed" only when real work started (a lead call reserved, a review round started) and reports the
  outcome when it stops. States: pending (answer received, waiting to run) -> spawning -> running
  (adopted by a live drive) -> started (real work began) -> done (outcome recorded) | cancelled.
- A drive that died is re-run by the next tick; a lead call whose result is unknown is never repeated
  automatically (reviews._reserve_lead refuses `lead_call_in_flight`), so the stop is reported instead.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import MaestroError, store

SCHEMA = """
CREATE TABLE IF NOT EXISTS continuations (
  cont_key TEXT PRIMARY KEY,           -- <run_id>:<decision id>: one per applied decision
  run_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  question_id TEXT,
  state TEXT NOT NULL CHECK (state IN ('pending','spawning','running','started','done','cancelled')),
  pid INTEGER,
  spawned_ts REAL,
  detail TEXT,                         -- json: what started / how the drive stopped
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""
SPAWN_GRACE_S = 60  # a spawned drive that never adopted its rows is presumed dead after this
STOPPED = ("needs_decision", "interrupted", "done", "cancelled", "draft")


def schedule(conn, run_id: str, key: str, reason: str, question_id: str | None = None) -> bool:
    """Inside the deciding tx: the follow-up this decision owes. Idempotent per key."""
    return bool(conn.execute("INSERT OR IGNORE INTO continuations (cont_key, run_id, reason, question_id, state,"
                             " created_at, updated_at) VALUES (?,?,?,?, 'pending', ?, ?)",
                             (f"{run_id}:{key}", run_id, reason, question_id, store.now(), store.now())).rowcount)


def _lock_free(root: Path, run_id: str) -> bool:
    path = root / ".maestro" / "runs" / run_id / "drive.lock"
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True  # released on close


def _alive(pid) -> bool:
    from .reviews import _alive as alive
    return bool(pid) and pid > 0 and alive(pid)  # a negative pid is tick's claim placeholder, never a process


def spawn_drive(root: Path, run_id: str) -> int:
    """`_autodrive RUN` detached (own session), like the review worker: same interpreter, isolated mode."""
    from .reviews import WORKER_MAIN, worker_paths
    log = root / ".maestro" / "runs" / run_id / "autodrive.log"
    # never hand the Slack service's tokens to a drive (its checks run candidate code with this environment)
    env = {k: v for k, v in os.environ.items() if "SLACK" not in k.upper()}
    with open(log, "ab") as out:
        proc = subprocess.Popen([sys.executable, "-I", "-c", WORKER_MAIN, json.dumps(worker_paths(root)), "_autodrive",
                                 run_id], cwd=root, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True, env=env)
    return proc.pid


def tick(root: Path, conn, spawn=spawn_drive) -> dict:
    """One pass: checkpoint questions for parked runs, then a drive for each run with due continuations."""
    from . import questions
    asked, started = [], []
    for (run_id,) in conn.execute("SELECT run_id FROM runs WHERE state='needs_decision'").fetchall():
        try:
            if q := questions.ensure_checkpoint(root, conn, run_id):
                asked.append(q["question_id"])
        except MaestroError:
            pass  # a run whose frozen plan is unreadable stays parked; status shows why
    rows = conn.execute("SELECT * FROM continuations WHERE state IN ('pending','spawning','running','started')"
                        " ORDER BY created_at").fetchall()
    for run_id in dict.fromkeys(r["run_id"] for r in rows):
        mine = [r for r in rows if r["run_id"] == run_id]
        run = store.get_run(conn, run_id)
        if run["state"] in ("done", "cancelled"):
            with store.tx(conn):
                conn.execute("UPDATE continuations SET state='cancelled', updated_at=? WHERE run_id=? AND state IN"
                             " ('pending','spawning')", (store.now(), run_id))
            continue
        if run["state"] == "needs_decision":  # an answer committed but its resume not consumed (crash between)
            try:
                questions.consume_resumes(root, conn, run_id)
            except MaestroError:
                pass
            run = store.get_run(conn, run_id)
        if not _lock_free(root, run_id):
            continue  # a drive is on it (it re-reads the state every pass)
        if run["state"] in STOPPED and not [r for r in mine if r["state"] in ("running", "started")]:
            continue  # still parked (e.g. one of two questions answered): the next decision unparks it
        with store.tx(conn):  # claim first, atomically: two schedulers never both spawn
            now = time.time()
            rows_now = conn.execute("SELECT * FROM continuations WHERE run_id=? AND state IN"
                                    " ('pending','spawning','running','started')", (run_id,)).fetchall()
            if any(r["state"] in ("running", "started") and _alive(r["pid"])
                   or r["state"] == "spawning" and now - (r["spawned_ts"] or 0) < SPAWN_GRACE_S for r in rows_now):
                continue
            token = -int(now * 1000)  # placeholder pid until the child exists
            conn.execute("UPDATE continuations SET state='spawning', pid=?, spawned_ts=?, updated_at=? WHERE run_id=?"
                         " AND state IN ('pending','spawning','running','started')", (token, now, store.now(), run_id))
        pid = spawn(root, run_id)
        with store.tx(conn):  # only rows still carrying our claim: never regress rows the child already adopted
            conn.execute("UPDATE continuations SET pid=?, updated_at=? WHERE run_id=? AND state='spawning' AND pid=?",
                         (pid, store.now(), run_id, token))
        started.append(run_id)
    return {"checkpoints": asked, "drives": started}


def _notify(conn, run_id: str, key: str, text: str, question_id: str | None = None) -> None:
    from .slack_bridge import enqueue
    enqueue(conn, key, run_id, question_id, "resumed" if ":resumed" in key else "report", text)


def autodrive(root: Path, conn, run_id: str) -> dict:
    """Body of the hidden `_autodrive RUN` command: one drive that adopts the run's due continuations."""
    from . import drive, questions
    with store.tx(conn):  # adopt rows nobody live owns (never steal another live drive's rows)
        for r in conn.execute("SELECT cont_key, state, pid FROM continuations WHERE run_id=? AND state IN"
                              " ('pending','spawning','running','started')", (run_id,)).fetchall():
            if r["state"] in ("running", "started") and r["pid"] != os.getpid() and _alive(r["pid"]):
                continue
            conn.execute("UPDATE continuations SET state='running', pid=?, updated_at=? WHERE cont_key=?",
                         (os.getpid(), store.now(), r["cont_key"]))
        mine = conn.execute("SELECT * FROM continuations WHERE run_id=? AND pid=? AND state='running'",
                            (run_id, os.getpid())).fetchall()
    told, lock = [], __import__("threading").Lock()

    def on_progress(kind: str, detail: dict) -> None:  # may run on a lead thread (mode C): its own connection
        with lock:
            if told:
                return
            told.append(kind)
        conn = store.connect(root / ".maestro")
        what = (f"{detail.get('task_id')} 구현 호출 시작 ({detail.get('job_id')})" if kind == "lead"
                else f"리뷰 라운드 {detail.get('round')} 시작")
        with store.tx(conn):
            for c in mine:
                conn.execute("UPDATE continuations SET state='started', detail=?, updated_at=? WHERE cont_key=?",
                             (json.dumps({"started": kind, **detail}), store.now(), c["cont_key"]))
                store.append_event(conn, run_id, "continuation_started", {"key": c["cont_key"], "kind": kind, **detail})
                _notify(conn, run_id, f"{c['cont_key']}:resumed", f"작업 재개: {what}", c["question_id"])
    try:
        out = drive.drive(root, conn, run_id, on_progress=on_progress)
    except MaestroError as e:
        out = {"run_id": run_id, "state": store.get_run(conn, run_id)["state"],
               "outcome": {"stopped": e.code, "message": str(e)}}
    if out.get("outcome", {}).get("stopped") == "drive_busy":  # another drive took the run: it owns the follow-up
        with store.tx(conn):
            conn.execute("UPDATE continuations SET state='pending', pid=NULL, updated_at=? WHERE run_id=? AND pid=?"
                         " AND state='running'", (store.now(), run_id, os.getpid()))
        return out
    asked = questions.ensure_checkpoint(root, conn, run_id) if out["state"] == "needs_decision" else None
    text = _final_text(conn, run_id, out, asked)
    with store.tx(conn):
        for c in mine:
            conn.execute("UPDATE continuations SET state='done', detail=?, updated_at=? WHERE cont_key=?",
                         (json.dumps({"outcome": out.get("outcome"), "state": out["state"], "started": bool(told)},
                                     default=str), store.now(), c["cont_key"]))
            store.append_event(conn, run_id, "continuation_done", {"key": c["cont_key"], "state": out["state"],
                                                                   "outcome": out.get("outcome"), "started": bool(told)})
        final_sent = out["state"] == "done" and conn.execute(  # the periodic reporter told it first
            "SELECT 1 FROM slack_outbox WHERE item_key=?", (f"report:{run_id}:final",)).fetchone()
        if mine and not final_sent:
            _notify(conn, run_id, f"{run_id}:report:{mine[-1]['cont_key']}", text)
    return {**out, "continuations": [c["cont_key"] for c in mine], "started": bool(told)}


def _final_text(conn, run_id: str, out: dict, asked: dict | None) -> str:
    state, outcome = out["state"], out.get("outcome") or {}
    if state == "done":
        sha = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='completion_verified' ORDER BY seq DESC"
                           " LIMIT 1", (run_id,)).fetchone()
        sha = sha and json.loads(sha[0]).get("candidate_sha")
        return (f"[{run_id}] 완료: 검증과 리뷰를 모두 통과했습니다. 최종 SHA {sha}. "
                f"결과 보고: .maestro/runs/{run_id}/result.md")
    if state == "needs_decision":
        q = f" 새 질문 {asked['question_id']}을 보냈습니다." if asked else ""
        return f"[{run_id}] 결정이 필요해 멈췄습니다 ({out.get('decision_reason') or outcome.get('stopped')}).{q}"
    return f"[{run_id}] 실행이 멈췄습니다: {outcome.get('stopped')} (상태 {state}). {outcome.get('message') or ''}".strip()


def status(conn, run_id: str) -> list[dict]:
    return [{k: r[k] for k in ("cont_key", "reason", "question_id", "state", "pid")} | {
        "detail": json.loads(r["detail"]) if r["detail"] else None}
        for r in conn.execute("SELECT * FROM continuations WHERE run_id=? ORDER BY created_at", (run_id,))]
