"""Real Slack + real Neon (ADR-0020): skipped unless MAESTRO_REAL_SLACK=1 and MAESTRO_REAL_NEON=1.

A throwaway real-mode demo project (system temp, canary brief); no lead ever runs (`serve` without the
autopilot), so the only model calls are Neon's (agy, effort low): classifying the lead's question,
voicing the notices, and answering the person. The person, on a phone, within MAESTRO_REAL_SLACK_SECONDS
(default 600): (1) says anything at the top level of the DM, (2) answers the posted question in its
thread, in their own words, that an empty list should raise an error (option A, without naming it). The runtime must apply the answer only through Neon's reading (evidence keeps
the verbatim text and Neon's intent), and every reply must be Neon's own text.
Needs the Slack Keychain tokens, ~/.config/maestro/slack-approver.json and a logged-in `agy`.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from importlib.resources import files
from pathlib import Path

import pytest

from maestro import neon_chat, questions, slack_bridge, store
from maestro.cli import Project, new, submit

pytestmark = pytest.mark.skipif(not (os.environ.get("MAESTRO_REAL_SLACK") == "1" and
                                     os.environ.get("MAESTRO_REAL_NEON") == "1"), reason="real Slack + Neon: opt-in")
APPROVER = Path("~/.config/maestro/slack-approver.json").expanduser()
REPO = Path(__file__).resolve().parents[1]


def _probe():
    spec = importlib.util.spec_from_file_location("probe_p8", REPO / "scripts" / "step0" / "probe_p8.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def project() -> tuple[Path, Project, str]:
    probe = _probe()
    root = Path(tempfile.mkdtemp(prefix="maestro-neon-live-")).resolve()
    data = json.loads(files("maestro.examples").joinpath("demo.json").read_text("utf-8"))
    cfg = probe.config([]) + f'\n[slack]\napprover_config = "{APPROVER}"\nvoice = "human_interface"\n'
    for rel, text in {**data["files"], "orchestration/models.yaml": probe.models_yaml(),
                      "orchestration/config.toml": cfg}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, "utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "neon live project"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    os.chdir(root)
    p = Project(root)
    run_id = new(p, "neon-live", b"Add a word-count helper for the demo.\n")["run_id"]
    fill = {"RUN": run_id, "MODE": "claude_lead", "LEAD": "claude", "REVIEWER": "codex"}
    sub = lambda doc: json.loads(json.dumps(doc), object_hook=lambda d: {
        k: (fill.get(v, v) if isinstance(v, str) else v) for k, v in d.items()})
    d = p.state_dir / f"inputs-{run_id}"
    d.mkdir(parents=True)
    (d / "brief.json").write_text(json.dumps(sub(data["brief"])))
    (d / "plan.json").write_text(json.dumps(sub(data["plan"])))
    submit(p, run_id, str(d / "brief.json"), str(d / "plan.json"))  # no lead runs
    return root, p, run_id


PHRASE = "빈 리스트는 오류로 처리해 줘"  # means option A; Neon must read it, the runtime applies it

def test_real_neon_talks_on_slack_and_its_reading_is_applied_by_the_runtime():
    pytest.importorskip("slack_sdk")
    root, p, run_id = project()
    conn = p.conn
    task = json.loads((p.state_dir / f"inputs-{run_id}" / "plan.json").read_text())["tasks"][0]["task_id"]
    asked = questions.ask(root, conn, run_id, {
        "asker": "claude_lead", "issue": "empty list",
        "text": "빈 리스트의 평균을 구하면 어떻게 할까요? 사양에는 정해져 있지 않습니다.",
        "options": [{"label": "오류를 낸다 (ValueError)"}, {"label": "None을 돌려준다"}],
        "blocked_tasks": [{"task_id": task, "resume_point": "implementing"}]})
    qid = asked["question_id"]
    q = questions._q(conn, run_id, qid)
    assert q["route"] == "human", dict(q)
    print(f"\n[live] {run_id}: question {qid} goes to Slack in Neon's words. On the phone: (1) say anything at the"
          f" top level, (2) in its thread, type exactly: {PHRASE}", flush=True)

    deadline = time.monotonic() + float(os.environ.get("MAESTRO_REAL_SLACK_SECONDS", "600"))

    def done():
        top = conn.execute("SELECT COUNT(*) FROM slack_turns WHERE question_id IS NULL AND state='done'").fetchone()[0]
        busy = conn.execute("SELECT 1 FROM slack_voice WHERE state='pending' UNION ALL SELECT 1 FROM slack_turns"
                            " WHERE state='pending' UNION ALL SELECT 1 FROM slack_outbox WHERE state NOT IN"
                            " ('sent','cancelled','failed') LIMIT 1").fetchone()
        return questions._q(conn, run_id, qid)["state"] == "answered" and top >= 1 and not busy

    WebClient, SocketModeClient, Response = slack_bridge._sdk()
    bot, app = slack_bridge.tokens(root)
    web = WebClient(token=bot, retry_handlers=[])
    assert slack_bridge.serve(root, conn, web, SocketModeClient(app_token=app, web_client=web), Response,
                              seconds=max(1.0, deadline - time.monotonic()), pilot=False, stop_when=done) == 0
    assert done(), "the person did not both talk and answer in time"

    ans = conn.execute("SELECT outcome, evidence FROM question_answers WHERE run_id=? AND question_id=?",
                       (run_id, qid)).fetchone()
    ev = json.loads(ans["evidence"])
    print("[answer]", ans["outcome"], ev.get("verbatim"), ev.get("interpreted_by", {}).get("intent"))
    assert ans["outcome"] == "applied"
    voiced = conn.execute("SELECT state, text, detail FROM slack_voice").fetchall()
    turns = conn.execute("SELECT turn_key, text, question_id, result FROM slack_turns ORDER BY created_at").fetchall()
    for v in voiced:
        print("[voice]", v["state"], (v["text"] or json.loads(v["detail"]))[:200] if v["text"] else json.loads(v["detail"]))
    for t in turns:
        r = json.loads(t["result"])
        print("[turn]", t["text"], "->", r.get("outcome"), r.get("intent"), r.get("rejected"))
    neon = conn.execute("SELECT method, adapter, ok FROM invocations WHERE role IN ('human_interface',"
                        "'chief_orchestrator') ORDER BY id").fetchall()
    print("[calls]", [tuple(r) for r in neon])
    assert all(r["adapter"] != "fake" for r in neon)
    assert "interpreted_by" in ev, ev                              # applied through Neon's reading
    assert ev["interpreted_by"]["intent"]["choice"] == "A", ev      # ...and the option the person meant
    applied = [t for t in turns if json.loads(t["result"]).get("outcome") == "answer_applied"]
    assert len(applied) == 1 and applied[0]["question_id"] == qid, [tuple(t) for t in turns]  # by the thread reply,
    assert ev["verbatim"] == applied[0]["text"]                    # whose words are the ones on record
    assert ev["verbatim"].strip().rstrip(".") == PHRASE.rstrip("."), ev["verbatim"]  # a known meaning: raise an error
    # (a keyword test cannot judge free wording; the reading itself stays Neon's, from words, not a button)
    # ...and say "raise an error": a reply about something else read as A fails here
    assert all(json.loads(t["result"]).get("outcome") == "chat" for t in turns if t["question_id"] is None)
    assert any(v["state"] == "done" for v in voiced)               # at least the question went out in Neon's words
    assert conn.execute("SELECT COUNT(*) FROM invocations WHERE role IN ('claude_lead','codex_lead','claude_reviewer',"
                        "'codex_reviewer')").fetchone()[0] == 0     # no lead or reviewer ever ran
    posted = [r[0] for r in conn.execute(
        "SELECT COALESCE(v.text, o.text) FROM slack_outbox o LEFT JOIN slack_voice v ON v.item_key = o.item_key"
        " AND v.state = 'done' WHERE o.state = 'sent' ORDER BY o.created_at, o.rowid")]
    for text in posted:
        print("[posted]", text)
    assert not [t for t in posted if neon_chat._INTERNAL_ID.search(t)], "an internal id reached the person"
    assert not conn.execute("SELECT item_key, error FROM slack_outbox WHERE state != 'sent'").fetchall()  # all delivered
    for t in turns:  # every message the person wrote got its reply, delivered
        applied_ = json.loads(t["result"]).get("outcome") == "answer_applied"
        assert conn.execute("SELECT 1 FROM slack_outbox WHERE state='sent' AND item_key=?",
                            (f"{slack_bridge.question_key(conn, run_id, qid)}:ack" if applied_
                             else f"chat:{t['turn_key']}",)).fetchone(), t["text"]
