"""P9 metrics.json: derived only from the state DB, idempotent, null + reason where data is missing."""

import json
from pathlib import Path

from maestro import drive, metrics
from maestro.cli import main
from maestro.examples.demo import prepare


def _nulls_have_reasons(doc, path="$"):
    if isinstance(doc, dict):
        if "value" in doc and doc["value"] is None:
            assert isinstance(doc.get("reason"), str) and doc["reason"], path
        for k, v in doc.items():
            _nulls_have_reasons(v, f"{path}.{k}")
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            _nulls_have_reasons(v, f"{path}[{i}]")


def test_metrics_of_a_driven_fake_run(tmp_path, capsys, monkeypatch):
    p, run_id = prepare("claude_lead", str(tmp_path / "d"))
    out = drive.drive(p.root, p.conn, run_id)
    path = Path(out["metrics"])
    data = path.read_bytes()
    m = json.loads(data)
    _nulls_have_reasons(m)
    assert m["state"] == "done" and {k: m["labels"][k] for k in ("adapters_mode", "real_calls", "fake_calls", "result")} == {
        "adapters_mode": "fake", "real_calls": 0, "fake_calls": 4, "result": "fake"}
    assert m["review_isolation"] == "packet_only"                      # fake calls run nothing to isolate
    assert m["driver"]["policy"] == "answer_accepted" and m["driver"]["last_stop"] == {"stopped": "done"}
    assert m["first_pass_rate"]["value"] == 0.0 and m["first_pass_rate"]["tasks"]["T-1"]["value"] is False
    eff = m["review_effect"]
    assert eff["findings"]["value"] == 1 and eff["answers"]["by_drive_policy"] == 1
    assert eff["findings_confirmed_by_fix"]["value"] == 1
    assert eff["known_defect_recall"]["value"] is None and eff["false_positives"]["value"] is None
    assert m["rework_rate"]["value"] == 1.0 and m["rework_rate"]["requirement_changes"] == 0
    assert m["usage"]["by_role"]["claude_lead"]["calls"] == 2
    assert m["usage"]["total"]["cost_usd"]["value"] is None            # the fake adapter reports nothing
    assert len(m["invocations"]) == 4 and all(i["real"] is False for i in m["invocations"])
    assert {(r["role"], r["jobs"], r["jobs_succeeded"]) for r in m["by_role_model"]} == {
        ("claude_lead", 2, 2), ("codex_reviewer", 2, 2)}
    assert m["human_intervention"]["questions"]["value"] == 0
    # idempotent: regenerated from the DB, byte for byte, by the writer and by `flow metrics`
    path.unlink()
    assert metrics.write(p.root, p.conn, run_id).read_bytes() == data
    monkeypatch.chdir(p.root)
    capsys.readouterr()
    assert main(["metrics", run_id]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["written"] and shown["metrics"] == m and path.read_bytes() == data


def test_cancel_writes_metrics_and_an_unplanned_run_gets_nulls(tmp_path, capsys, monkeypatch):
    p, _ = prepare("claude_lead", str(tmp_path / "d"))
    monkeypatch.chdir(p.root)
    capsys.readouterr()
    main(["new", "--topic", "x"])
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert main(["metrics", run_id]) == 0                              # a draft: printed, not written
    assert json.loads(capsys.readouterr().out)["written"] is False and not metrics.path(p.root, run_id).exists()
    assert main(["cancel", run_id]) == 0
    m = json.loads(metrics.path(p.root, run_id).read_text())
    _nulls_have_reasons(m)
    assert m["state"] == "cancelled" and m["first_pass_rate"]["value"] is None and m["rework_rate"]["value"] is None
    assert m["time"]["ended_at"] and m["time"]["agent_time_sum_s"]["value"] is None


def test_usage_sums_reported_tokens_and_never_invents_cost():
    rows = [{"ok": True, "real": True, "usage": {"tokens": {"input_tokens": 10, "output_tokens": 5, "tier": "x"},
                                                 "cost_usd": 0.01}},
            {"ok": True, "real": True, "usage": {"tokens": {"input_tokens": 7, "output_tokens": 3}}},
            {"ok": False, "real": True, "usage": None}]
    u = metrics._usage(rows)
    assert u["tokens"]["value"] == {"input_tokens": 17, "output_tokens": 8} and u["tokens"]["reported_calls"] == 2
    assert u["cost_usd"]["value"] == 0.01 and u["cost_usd"]["reported_calls"] == 1
    assert metrics._usage(rows[1:])["cost_usd"] == {
        "value": None, "reason": metrics._usage(rows[1:])["cost_usd"]["reason"], "reported_calls": 0,
        "basis": "provider-reported estimate, as returned by the CLI"}


def test_waiting_time_is_the_closed_needs_decision_intervals():
    ev = lambda ts, f, t: {"ts": f"2026-12-17T00:00:{ts:02d}+00:00", "from_state": f, "to_state": t}
    run = {"created_at": "2026-12-17T00:00:00+00:00"}
    events = [ev(1, "draft", "specified"), ev(5, "implementing", "needs_decision"),
              ev(25, "needs_decision", "implementing"), ev(30, "responding", "done")]
    t = metrics._time(run, events)
    assert t["elapsed_s"]["value"] == 30 and t["waiting_for_decision_s"]["value"] == 20 and t["active_s"]["value"] == 10
    t = metrics._time(run, events[:2])                                  # still parked: the open interval is not counted
    assert t["waiting_for_decision_s"]["value"] == 0 and t["waiting_open_since"].endswith(":05+00:00")
    assert t["ended_at"] is None
