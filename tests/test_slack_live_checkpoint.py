"""Real Slack checkpoint test (ADR-0018): skipped unless MAESTRO_REAL_SLACK=1. A person answers on a phone.

A canary run with fake model adapters (no model calls) spends its review budget and parks. The real
`serve` loop posts the runtime's checkpoint question to the registered DM; the approver answers it (button
or thread reply) within MAESTRO_REAL_SLACK_SECONDS (default 600). The test never calls drive after the
park: the autopilot in `serve` must start a detached drive that finishes the run. Slack's own DM history
must then show exactly one "작업 재개" and one completion message, and a second session posts nothing twice.
Needs the Keychain tokens and ~/.config/maestro/slack-approver.json.
"""

import collections
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from maestro import autopilot, questions, slack_bridge

from acceptance import calls, state
from test_acceptance_hitl import parked

pytestmark = pytest.mark.skipif(os.environ.get("MAESTRO_REAL_SLACK") != "1", reason="real Slack: opt-in")
APPROVER = Path("~/.config/maestro/slack-approver.json").expanduser()


def _settled(conn, run_id):
    return state(conn, run_id) == "done" and not conn.execute(
        "SELECT 1 FROM continuations WHERE run_id=? AND state NOT IN ('done','cancelled')", (run_id,)).fetchone()


def test_real_slack_checkpoint_answer_alone_finishes_the_run(repo):
    pytest.importorskip("slack_sdk")
    started = time.time()
    run_id, conn, out = parked(repo)
    qid = out["outcome"]["question_id"]
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{APPROVER}"\n')
    print(f"\n[live] run {run_id} parked; question {qid} is going to the Slack DM. Answer it on the phone.", flush=True)

    # one long-lived `maestro slack serve`, as a person runs it (every new session re-asks open questions)
    maestro = Path(sys.executable).with_name("maestro")
    serve = subprocess.Popen([str(maestro), "slack", "serve"], cwd=repo.root)
    try:
        deadline = time.monotonic() + float(os.environ.get("MAESTRO_REAL_SLACK_SECONDS", "600"))
        while time.monotonic() < deadline and not (_settled(conn, run_id) and not conn.execute(
                "SELECT 1 FROM slack_outbox WHERE run_id=? AND state NOT IN ('sent','cancelled','failed')",
                (run_id,)).fetchone()):
            assert serve.poll() is None, f"slack serve exited {serve.returncode}"
            time.sleep(2)
    finally:
        serve.send_signal(signal.SIGTERM)                               # stops after the current pass
        assert serve.wait(60) == 0
    assert questions._q(conn, run_id, qid)["state"] == "answered"
    assert _settled(conn, run_id), autopilot.status(conn, run_id)
    assert calls(conn, run_id, "claude_lead") == 2 and calls(conn, run_id, "codex_reviewer") == 2
    sent = conn.execute("SELECT count(*) FROM slack_outbox WHERE state='sent'").fetchone()[0]

    assert slack_bridge.serve_cli(repo.root, conn, 20, False) == 0     # reconnect: nothing applied or posted twice
    assert calls(conn, run_id, "claude_lead") == 2
    assert conn.execute("SELECT count(*) FROM slack_outbox WHERE state='sent'").fetchone()[0] == sent
    for row in conn.execute("SELECT kind, state, substr(text,1,70) t FROM slack_outbox ORDER BY created_at"):
        print(dict(row))

    # what Slack itself shows, top level and in the question's thread
    web_client = slack_bridge._sdk()[0]
    t = slack_bridge.SlackTransport(web_client(token=slack_bridge.tokens(repo.root)[0], retry_handlers=[]))
    dm, oldest = slack_bridge.load_identity(repo.root)["dm_channel"], f"{started - 5:.6f}"
    q_ts = questions._q(conn, run_id, qid)["slack_ts"]
    seen = {m["ts"]: m for m in t.messages(dm, oldest=oldest)}
    seen.update({m["ts"]: m for m in t.messages(dm, q_ts, oldest=oldest)})
    mine = [m for m in seen.values() if run_id in (m.get("text") or "") or slack_bridge.item_key_of(m)]
    texts = [m.get("text") or "" for m in sorted(mine, key=lambda m: float(m["ts"]))]
    for x in texts:
        print("[slack]", x[:90])
    keys = collections.Counter(k for m in mine if (k := slack_bridge.item_key_of(m)))
    assert keys and set(keys.values()) == {1}, keys
    assert sum(x.startswith("작업 재개") for x in texts) == 1, texts
    assert sum(f"[{run_id}] 완료" in x for x in texts) == 1, texts
