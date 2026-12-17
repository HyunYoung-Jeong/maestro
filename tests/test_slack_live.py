"""Real Slack test (spec 4.7): skipped unless MAESTRO_REAL_SLACK=1. A person answers on a phone.

Canary run with fake model adapters (no model calls). One human question about one more review
round is posted to the registered DM; the approver replies in its thread and taps a button within
MAESTRO_REAL_SLACK_SECONDS (default 300). Then a second `serve` session must not post or apply
anything twice. Needs the Keychain tokens and ~/.config/maestro/slack-approver.json.
"""

import os
from pathlib import Path

import pytest

from maestro import slack_bridge

from test_questions import HUMAN, ask, budget_exhausted_run, classify_as, count, resumed_events

pytestmark = pytest.mark.skipif(os.environ.get("MAESTRO_REAL_SLACK") != "1", reason="real Slack: opt-in")
APPROVER = Path("~/.config/maestro/slack-approver.json").expanduser()


def test_real_slack_question_answer_resume(repo):
    run_id, conn = budget_exhausted_run(repo)
    cfg = repo.root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[slack]\napprover_config = "{APPROVER}"\n')
    classify_as(repo, HUMAN)
    qid = ask(repo, run_id, issue="canary: one more review round?", text="canary lead log",
              checkpoint=True)["question_id"]

    seconds = float(os.environ.get("MAESTRO_REAL_SLACK_SECONDS", "300"))
    assert slack_bridge.serve_cli(repo.root, conn, seconds, False) == 0
    q = conn.execute("SELECT state FROM questions WHERE run_id=? AND question_id=?", (run_id, qid)).fetchone()
    assert q["state"] == "answered", dict(q)
    assert len(resumed_events(conn, run_id)) == 1
    sent = count(conn, "SELECT count(*) FROM slack_outbox WHERE state='sent'")

    assert slack_bridge.serve_cli(repo.root, conn, 20, False) == 0  # reconnect: nothing applied or posted twice
    assert len(resumed_events(conn, run_id)) == 1
    assert count(conn, "SELECT count(*) FROM slack_outbox WHERE state='sent'") - sent <= 1  # at most a final report
    for row in conn.execute("SELECT kind, state, substr(text,1,60) t FROM slack_outbox ORDER BY created_at"):
        print(dict(row))
