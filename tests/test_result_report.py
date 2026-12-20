"""P1-4 result.md: written with metrics.json from the same DB snapshot, recreated without model calls."""

import json
import re
from pathlib import Path

import pytest

from maestro import drive, metrics, result_report
from maestro.cli import main
from maestro.examples.demo import prepare


def _ninv(conn, run_id):
    return conn.execute("SELECT COUNT(*) FROM invocations WHERE run_id=?", (run_id,)).fetchone()[0]


def _driven(tmp_path, execution="claude_lead"):
    p, run_id = prepare(execution, str(tmp_path / "d"))
    out = drive.drive(p.root, p.conn, run_id)
    assert out["state"] == "done"
    return p, run_id


@pytest.mark.parametrize("execution", ["claude_lead", "parallel"])
def test_result_md_matches_db_and_metrics(tmp_path, execution):
    p, run_id = _driven(tmp_path, execution)
    md = metrics.result_path(p.root, run_id).read_text()
    m = json.loads(metrics.path(p.root, run_id).read_text())
    c = p.conn
    ev = json.loads(c.execute("SELECT payload FROM events WHERE run_id=? AND type='completion_verified'",
                              (run_id,)).fetchone()[0])
    sha, cid = ev["candidate_sha"], ev["candidate_id"]
    assert c.execute("SELECT candidate_sha FROM candidates WHERE run_id=? AND candidate_id=?",
                     (run_id, cid)).fetchone()[0] == sha
    assert f"- Final candidate SHA: `{sha}`" in md and f"- Reviewed SHA (last review round): `{sha}`" in md
    assert "- Final and reviewed SHA match: yes" in md
    # AC-1 evidence is the passed validation of the final candidate, with its log hash
    val = c.execute("SELECT id, results FROM validations WHERE run_id=? AND candidate_id=? AND passed=1"
                    " ORDER BY id DESC LIMIT 1", (run_id, cid)).fetchone()
    ac1 = next(line for line in md.splitlines() if line.startswith("| AC-1 |"))
    for chk in json.loads(val["results"]):
        assert f"validation #{val['id']} {chk['check']}: passed" in ac1 and chk["log_sha256"][:12] in ac1
    jobs = [r[0] for r in c.execute("SELECT job_id FROM review_jobs WHERE run_id=? AND candidate_id=?", (run_id, cid))]
    assert jobs and any(j in ac1 for j in jobs)
    # call counts: result.md == metrics.json == DB
    n = _ninv(c, run_id)
    assert m["usage"]["total"]["calls"] == n and f"- Calls: {n} (" in md
    assert len(re.findall(r"^\| \d+ \| ", md.split("## Model calls")[1].split("##")[0], re.M)) == n
    for role, u in m["usage"]["by_role"].items():
        assert u["calls"] == c.execute("SELECT COUNT(*) FROM invocations WHERE run_id=? AND role=?",
                                       (run_id, role)).fetchone()[0]
        assert f"- {role}: {u['calls']} calls, cost USD not reported" in md
    # the fake adapter reports no cost: "not reported", never 0
    assert m["usage"]["total"]["cost_usd"]["value"] is None and "- Cost USD: not reported" in md
    rows = re.findall(r"^\| \d+ \| .*$", md.split("## Model calls")[1].split("##")[0], re.M)
    assert rows and all(r.endswith("| not reported |") for r in rows)       # per-call cost column
    section = md.split("## Findings")[1].split("\n## ")[0]
    assert "accepted" in section                                           # the recorded response, as recorded
    assert "verified on" in section                                        # the later candidate that fixed it
    assert f"./dev/flow metrics {run_id}" in md


def test_deleted_result_md_is_recreated_without_model_calls(tmp_path, capsys, monkeypatch):
    p, run_id = _driven(tmp_path)
    res, met = metrics.result_path(p.root, run_id), metrics.path(p.root, run_id)
    md, mdata, n = res.read_bytes(), met.read_bytes(), _ninv(p.conn, run_id)
    res.unlink()
    metrics.write(p.root, p.conn, run_id)
    assert res.read_bytes() == md and met.read_bytes() == mdata and _ninv(p.conn, run_id) == n
    res.unlink()                                                                 # and by `flow metrics`
    monkeypatch.chdir(p.root)
    assert main(["metrics", run_id]) == 0
    assert res.read_bytes() == md and _ninv(p.conn, run_id) == n


def test_render_failure_keeps_metrics_and_next_write_recreates_both(tmp_path, monkeypatch):
    p, run_id = _driven(tmp_path)
    res, met = metrics.result_path(p.root, run_id), metrics.path(p.root, run_id)
    md, mdata = res.read_bytes(), met.read_bytes()
    res.unlink()
    met.unlink()

    def boom(*a, **k):
        raise RuntimeError("render failed")
    real = result_report.render
    monkeypatch.setattr(result_report, "render", boom)
    with pytest.raises(RuntimeError, match="render failed"):
        metrics.write(p.root, p.conn, run_id)
    assert met.read_bytes() == mdata and not res.exists()                      # metrics.json is consistent
    monkeypatch.setattr(result_report, "render", real)
    metrics.write(p.root, p.conn, run_id)
    assert res.read_bytes() == md and met.read_bytes() == mdata


def test_cancelled_run_without_plan_gets_a_result(tmp_path, capsys, monkeypatch):
    p, _ = prepare("claude_lead", str(tmp_path / "d"))
    monkeypatch.chdir(p.root)
    capsys.readouterr()
    main(["new", "--topic", "x"])
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert main(["cancel", run_id]) == 0
    md = metrics.result_path(p.root, run_id).read_text()
    assert "- Final state: **cancelled**" in md and "No candidate was submitted." in md
    assert "- Goal: not reported" in md and "- Cost USD: not reported" in md
