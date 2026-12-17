"""Real Slack test (spec 4.7): skipped unless MAESTRO_REAL_SLACK=1. A person answers on a phone.

Canary run with fake model adapters (no model calls). One human question about one more review
round is posted to the registered DM; the approver replies in its thread and taps a button within
MAESTRO_REAL_SLACK_SECONDS (default 300). Then a second `serve` session must not post or apply
anything twice: Slack's own DM history (and the question's thread) must show each maestro item key once.
Needs the Keychain tokens and ~/.config/maestro/slack-approver.json.
"""

import collections
import os
import time
from pathlib import Path

import pytest

from maestro import slack_bridge

from test_questions import HUMAN, ask, budget_exhausted_run, classify_as, count, resumed_events

pytestmark = pytest.mark.skipif(os.environ.get("MAESTRO_REAL_SLACK") != "1", reason="real Slack: opt-in")
APPROVER = Path("~/.config/maestro/slack-approver.json").expanduser()


def test_real_slack_question_answer_resume(repo):
    started = time.time()
    run_id, conn = budget_exhausted_run(repo)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{APPROVER}"\n')
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="canary: one more review round?", text="canary lead log",
              checkpoint=True)["question_id"]

    seconds = float(os.environ.get("MAESTRO_REAL_SLACK_SECONDS", "300"))
    assert slack_bridge.serve_cli(repo.root, conn, seconds, False) == 0
    q = conn.execute("SELECT state, slack_ts FROM questions WHERE run_id=? AND question_id=?", (run_id, qid)).fetchone()
    assert q["state"] == "answered", dict(q)
    assert len(resumed_events(conn, run_id)) == 1
    sent = count(conn, "SELECT count(*) FROM slack_outbox WHERE state='sent'")

    assert slack_bridge.serve_cli(repo.root, conn, 20, False) == 0  # reconnect: nothing applied or posted twice
    assert len(resumed_events(conn, run_id)) == 1
    assert count(conn, "SELECT count(*) FROM slack_outbox WHERE state='sent'") - sent <= 1  # at most a final report
    for row in conn.execute("SELECT kind, state, substr(text,1,60) t FROM slack_outbox ORDER BY created_at"):
        print(dict(row))

    # what Slack itself shows: every message since the test started, top level and in the question's thread
    web_client = slack_bridge._sdk()[0]
    t = slack_bridge.SlackTransport(web_client(token=slack_bridge.tokens(repo.root)[0], retry_handlers=[]))
    dm, oldest = slack_bridge.load_identity(repo.root)["dm_channel"], f"{started - 5:.6f}"
    seen = {m["ts"]: m for m in t.messages(dm, oldest=oldest)}
    seen.update({m["ts"]: m for m in t.messages(dm, q["slack_ts"], oldest=oldest)})
    keys = collections.Counter(k for m in seen.values() if (k := slack_bridge.item_key_of(m)))
    print(dict(keys))
    assert keys and set(keys.values()) == {1}, keys
