"""SQLite state store (`.maestro/state.sqlite3`): runs, artifact hashes, submissions,
and an append-only event log with monotonically increasing `seq`."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import MaestroError
from .runs import transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  state TEXT NOT NULL,
  resume_state TEXT,
  topic TEXT,
  base_sha TEXT NOT NULL,
  context_version INTEGER NOT NULL,
  brief_version INTEGER,
  plan_version INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, path)
);
CREATE TABLE IF NOT EXISTS submissions (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  plan_version INTEGER NOT NULL,
  brief_version INTEGER NOT NULL,
  brief_sha256 TEXT NOT NULL,
  plan_sha256 TEXT NOT NULL,
  routing_sha256 TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, plan_version)
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  from_state TEXT,
  to_state TEXT,
  payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  plan_version INTEGER NOT NULL,
  task_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL,
  candidate_sha TEXT NOT NULL,
  base_sha TEXT NOT NULL,
  path TEXT NOT NULL,                 -- run-relative dir holding candidate.json + change.diff
  seq INTEGER NOT NULL,               -- per run, increasing; the highest is the latest submission
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, plan_version, task_id, candidate_id)
);
CREATE TABLE IF NOT EXISTS validations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  candidate_id TEXT NOT NULL,
  passed INTEGER,                     -- NULL while a validation runs (its claim: pid)
  results TEXT NOT NULL,              -- [{check, status: passed|failed|not_run, exit_code, ...}]
  created_at TEXT NOT NULL,
  pid INTEGER,
  checks_sha256 TEXT                  -- the check config the results came from
);
CREATE TABLE IF NOT EXISTS review_jobs (
  job_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  brief_version INTEGER NOT NULL,
  plan_version INTEGER NOT NULL,
  candidate_id TEXT NOT NULL,
  round INTEGER NOT NULL,
  scope_id TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  review_slot_id TEXT NOT NULL,
  phase TEXT NOT NULL,
  role TEXT NOT NULL,
  level TEXT NOT NULL,
  packet_id TEXT NOT NULL,
  spec TEXT,                          -- json frozen at creation: role, reviewer, owner, adapter, role_cfg, isolation
  state TEXT NOT NULL CHECK (state IN ('queued','running','done','failed','interrupted')),
  pid INTEGER,
  heartbeat_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  result_ref TEXT,
  failure TEXT,
  failure_detail TEXT,
  poll_count INTEGER NOT NULL DEFAULT 0,
  short_polls INTEGER NOT NULL DEFAULT 0,
  created_ts REAL NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (run_id, brief_version, plan_version, candidate_id, round, scope_id, reviewer,
          review_slot_id, phase)
);
CREATE TABLE IF NOT EXISTS invocations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  attempt_id TEXT NOT NULL,
  method TEXT NOT NULL,               -- review | implement
  role TEXT NOT NULL,
  adapter TEXT NOT NULL,
  ok INTEGER,                         -- NULL while the call is in flight (or was killed)
  result TEXT,                        -- json of dataclasses.asdict(InvocationResult)
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS responses (
  job_id TEXT NOT NULL REFERENCES review_jobs(job_id),
  author TEXT NOT NULL,
  run_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL,
  stale INTEGER NOT NULL,             -- 1 = for an old candidate/round/plan: history only
  doc TEXT NOT NULL,
  doc_sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (job_id, author)
);
CREATE TABLE IF NOT EXISTS lead_calls (   -- one reservation per headless lead call (reviews._reserve_lead)
  run_id TEXT NOT NULL,
  plan_version INTEGER NOT NULL,
  task_id TEXT NOT NULL,
  slot INTEGER NOT NULL,              -- the task's n-th implementation under the plan (1 + rework rounds)
  attempt INTEGER NOT NULL,           -- 1; +1 only by an explicit retry or after lead_no_changes
  job_id TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, plan_version, task_id, slot, attempt)
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def runtime_origin() -> dict:
    """Install source of the running runtime (pin, or dev path + SHA + dirty): see install.origin."""
    from .install import origin
    return dict(origin())


# Bump on any incompatible table change. Pre-alpha: no migrations; an older state DB is refused.
SCHEMA_VERSION = 4  # 2: specialist_jobs.timeout_s replaces lease_s; 3: slack_outbox failed state + attempt columns;
# 4: Slack conversation with Neon (slack_voice, slack_turns, slack_inbox.context)


def _check_version(conn, state_dir: Path) -> None:
    if (v := conn.execute("PRAGMA user_version").fetchone()[0]) != SCHEMA_VERSION:
        conn.close()
        raise MaestroError(f"{state_dir / 'state.sqlite3'} has state schema v{v}, this maestro needs "
                           f"v{SCHEMA_VERSION}: recreate .maestro state (move it aside and start a new run)",
                           code="schema_outdated", found=v, expected=SCHEMA_VERSION)


def connect_readonly(state_dir: Path) -> sqlite3.Connection:
    """The existing state DB for a view: SQLite refuses every write, and nothing is created or upgraded (only
    its own -shm/-wal side files may appear, as for any reader). Raises no_state if there is no DB."""
    path = state_dir.absolute() / "state.sqlite3"
    if not path.is_file():
        raise MaestroError(f"{state_dir} holds no Maestro state: no run was started in this project", code="no_state")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    _check_version(conn, state_dir)
    return conn


def connect(state_dir: Path) -> sqlite3.Connection:
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(state_dir / "state.sqlite3", isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    if conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")  # stamped first: a racing opener sees it
    _check_version(conn, state_dir)
    conn.executescript(SCHEMA)
    from . import (autopilot, decisions, integration, memory_bridge, neon_chat, questions, reporting,  # late:
                   slack_bridge, specialists)  # they import this module
    conn.executescript(memory_bridge.SCHEMA + decisions.SCHEMA + questions.SCHEMA + slack_bridge.SCHEMA
                       + reporting.SCHEMA + integration.SCHEMA + specialists.SCHEMA + autopilot.SCHEMA
                       + neon_chat.SCHEMA)
    return conn


# connection id -> runs that reached done/cancelled/needs_decision in the open transaction
_PUBLISH: dict[int, set[str]] = {}
PUBLISH_STATES = frozenset({"done", "cancelled", "needs_decision"})


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        _PUBLISH.pop(id(conn), None)
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    for run_id in sorted(_PUBLISH.pop(id(conn), ())):
        _publish_metrics(conn, run_id)


def _publish_metrics(conn, run_id: str) -> None:
    """After a committed transition to done, cancelled or needs_decision (any process: CLI, drive, worker):
    regenerate the run's metrics.json. A metrics problem never fails the transition that triggered it."""
    db = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if not db:  # in-memory DB: no project to write into
        return
    from . import metrics  # late: metrics imports this module
    try:
        metrics.write(Path(db).parent.parent, conn, run_id)
    except Exception as e:  # noqa: BLE001 - publication never raises into the committed transition
        try:
            with tx(conn):
                append_event(conn, run_id, "metrics_publish_failed", {"error": f"{type(e).__name__}: {e}"[:500]})
        except Exception:  # noqa: BLE001
            pass


def append_event(conn, run_id: str, type_: str, payload: dict,
                 from_state: str | None = None, to_state: str | None = None) -> int:
    payload = {**payload, "runtime": runtime_origin()}
    cur = conn.execute(
        "INSERT INTO events (run_id, ts, type, from_state, to_state, payload) VALUES (?,?,?,?,?,?)",
        (run_id, now(), type_, from_state, to_state, json.dumps(payload, ensure_ascii=False)))
    return cur.lastrowid


def get_run(conn, run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise MaestroError(f"unknown run {run_id!r}", code="unknown_run", run_id=run_id)
    return row


def apply_transition(conn, run_id: str, event: str, payload: dict, **updates) -> int:
    """Move a run by `event` (validated against runs.TRANSITIONS) and log it.
    Must be called inside tx(). Returns the event seq."""
    run = get_run(conn, run_id)
    old = run["state"]
    new = transition(old, event, run["resume_state"])
    # Remember where to come back to when parking the run; clear it on return.
    updates["resume_state"] = old if new in ("needs_decision", "interrupted") else None
    updates.update(state=new, updated_at=now())
    if new in PUBLISH_STATES:
        _PUBLISH.setdefault(id(conn), set()).add(run_id)
    cols = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE runs SET {cols} WHERE run_id=?", (*updates.values(), run_id))
    return append_event(conn, run_id, event, payload, old, new)


def record_artifact(conn, run_id: str, path: str, digest: str) -> None:
    row = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND path=?",
                       (run_id, path)).fetchone()
    if row is None:
        conn.execute("INSERT INTO artifacts (run_id, path, sha256, created_at) VALUES (?,?,?,?)",
                     (run_id, path, digest, now()))
    elif row["sha256"] != digest:
        raise MaestroError(f"{path} already recorded with a different hash",
                           code="artifact_conflict", path=path)


def freeze(conn, run_id: str, run_dir: Path, rel: str, data: bytes) -> tuple[str, bool]:
    """Freeze a run artifact. Must run inside tx(): the SQLite record is authoritative, so an
    unrecorded file left by a failed attempt is replaced, a recorded one never is."""
    from .artifacts import replace_file, sha256  # late: artifacts is a leaf, keep store's imports small
    digest = sha256(data)
    recorded = artifact_sha(conn, run_id, rel)
    if recorded is not None:
        if recorded != digest:
            raise MaestroError(f"{rel} is already recorded with different content; it cannot be replaced",
                               code="artifact_conflict", path=rel, sha256=recorded)
        return digest, False
    replace_file(run_dir / rel, data)
    record_artifact(conn, run_id, rel, digest)
    return digest, True


def read_frozen(conn, run_id: str, run_dir: Path, rel: str) -> bytes | None:
    """The bytes of a recorded run artifact, read once and checked against the recorded hash;
    None if unrecorded, absent, a symlink or changed. Callers parse exactly these bytes."""
    from .artifacts import sha256  # late: see freeze
    digest = artifact_sha(conn, run_id, rel)
    path = run_dir / rel
    if digest is None or path.is_symlink():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if sha256(data) == digest else None


def artifact_sha(conn, run_id: str, path: str) -> str | None:
    row = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND path=?",
                       (run_id, path)).fetchone()
    return row["sha256"] if row else None


def last_seq(conn, run_id: str) -> int | None:
    return conn.execute("SELECT MAX(seq) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
