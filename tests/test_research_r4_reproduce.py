"""R4 (ADR-0024): `reproduce = {runs, tolerance}` runs a check N times with MAESTRO_REPLICATE=1..N and fails it
as `not_reproducible` when a metric's spread exceeds its tolerance; the lead gets that as a fixable check.
Fake adapters at the model boundary; real checks, Git and drive."""

import json
import sys

import pytest

from maestro import reviews

from acceptance import drive, prompts, single

# metrics: rmse depends on the replicate only if src/resume.py says 'noisy'; rep is the replicate number
CHECK = [sys.executable, "-c", """
import json, os, pathlib
k = int(os.environ['MAESTRO_REPLICATE'])
noisy = 'noisy' in pathlib.Path('src/resume.py').read_text()
m = {'rmse': 0.5 + (0.01 * k if noisy else 0.0), 'rep': k, 'label': 'fit'}
pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text(json.dumps(m))
"""]
REPRO = 'outputs = true\nreproduce = {runs = 3, tolerance = {rmse = 1e-9, label = 0}}\n'


def _results(conn, run_id):
    import json
    return [json.loads(r[0]) for r in conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT"
                                                   " NULL ORDER BY id", (run_id,))]


def test_a_deterministic_check_reproduces(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "calm = 1\n"}}}, check=CHECK,
                          extra_checks=REPRO)
    assert drive(repo, run_id)["state"] == "done"
    (c,) = _results(conn, run_id)[0]
    assert c["status"] == "passed" and [r["replicate"] for r in c["replicates"]] == [1, 2, 3]
    rows = {r["metric"]: r for r in c["reproduction"]}
    assert rows["rmse"]["ok"] is True and rows["rmse"]["spread"] == 0 and rows["label"]["ok"] is True
    assert rows["rep"] == {"metric": "rep", "values": [1, 2, 3], "spread": 2, "tolerance": None, "ok": None}
    assert c["metrics"]["rep"] == 1                         # the record's own metrics: the first replicate's
    assert len({r["outputs_dir"] for r in c["replicates"]}) == 3


def test_a_check_that_does_not_reproduce_is_fixed_by_the_lead(repo):
    scen = {"claude_lead#1": {"write": {"src/resume.py": "noisy = 1\n"}},
            "claude_lead#2": {"write": {"src/resume.py": "calm = 1\n"}}}
    run_id, conn = single(repo, scen, check=CHECK, extra_checks=REPRO)
    assert drive(repo, run_id)["state"] == "done"
    first, second = _results(conn, run_id)
    c = first[0]
    assert c["status"] == "failed" and c["reason"] == "not_reproducible" and c["exit_code"] == 0
    rmse = next(r for r in c["reproduction"] if r["metric"] == "rmse")
    assert rmse["ok"] is False and rmse["values"] == [0.51, 0.52, 0.53] and "rmse spread" in c["reproduce_problem"]
    assert reviews._fixable(first) and second[0]["status"] == "passed"
    fix = prompts(repo, run_id)[1]
    assert "not_reproducible" in fix and "rmse spread 0.02 > tolerance 1e-09" in fix


def test_a_failing_replicate_ends_the_series(repo):
    fail2 = [sys.executable, "-c", "import json, os, pathlib, sys; k = os.environ['MAESTRO_REPLICATE']; "
                                   "pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text('{}'); "
                                   "sys.exit(k == '2')"]
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=fail2,
                          extra_checks="outputs = true\nreproduce = {runs = 4}\n")
    drive(repo, run_id)
    c = _results(conn, run_id)[0][0]
    assert c["status"] == "failed" and c["exit_code"] == 1 and c["replicate"] == 2
    assert [r["replicate"] for r in c["replicates"]] == [1, 2] and "reproduction" not in c


def test_strings_and_missing_metrics_under_a_tolerance():
    recs = [{"metrics": {"label": "a", "x": 1}}, {"metrics": {"label": "b"}}]
    rows = {r["metric"]: r for r in reviews.reproduction(recs, {"label": 0, "x": 0.5})}
    assert rows["label"]["ok"] is False and rows["x"]["ok"] is False and rows["x"]["values"] == [1, None]
    assert reviews.reproduction([{"metrics": {"y": 2}}, {}], {}) == [
        {"metric": "y", "values": [2, None], "spread": None, "tolerance": None, "ok": None}]


@pytest.mark.parametrize("rep,outputs", [({"runs": 1}, True), ({"runs": True}, True), ({"runs": 21}, True),
                                         ({"runs": 2, "tolerance": {"a.b": 1}}, True),
                                         ({"runs": 2, "tolerance": {"a": -1}}, True),
                                         ({"runs": 2, "tolerance": {"a": True}}, True),
                                         ({"runs": 2, "extra": 1}, True), ({}, True), (2, True),
                                         ({"runs": 2}, False)])
def test_bad_reproduce_config_is_not_run(rep, outputs):
    assert reviews.reproduce_problem(rep, {"outputs": outputs})


def test_without_reproduce_there_is_no_replicate(repo, monkeypatch):
    monkeypatch.delenv("MAESTRO_REPLICATE", raising=False)  # not inherited from a parent that is a check
    check = [sys.executable, "-c", "import os, sys; sys.exit('MAESTRO_REPLICATE' in os.environ)"]
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=check,
                          extra_checks="outputs = true\n")
    assert drive(repo, run_id)["state"] == "done"
    c = _results(conn, run_id)[0][0]
    assert not {"replicate", "replicates", "reproduction"} & set(c)


# --- Codex review of R4: regressions -------------------------------------------------------------------------

def _rows(values, tol):
    return reviews.reproduction([{"metrics": {"m": v}} for v in values], {} if tol is None else {"m": tol})[0]


def test_spreads_are_compared_as_written():
    assert _rows([0.51, 0.52, 0.53], 0.02)["ok"] is True
    assert _rows([9007199254740992.0, 9007199254740993], 0)["ok"] is False


def test_spreads_beyond_floats_stay_json():
    row = _rows([-1e308, 1e308], None)
    json.loads(json.dumps(row, allow_nan=False))
    row = _rows([10 ** 310, 1.0], 1)
    assert row["ok"] is False and json.loads(json.dumps(row, allow_nan=False))


def test_huge_integer_tolerance_is_accepted():
    assert reviews.reproduce_problem({"runs": 2, "tolerance": {"m": 10 ** 310}}, {"outputs": True}) is None


def test_diagnostic_distinguishes_close_values(repo):
    rec = {"metrics": {"m": 1.0}}
    rows = reviews.reproduction([rec, {"metrics": {"m": 2.0000001}}], {"m": 1})
    assert rows[0]["ok"] is False and rows[0]["spread_exact"] == "1.0000001"


def test_a_replicate_that_changes_the_checkout_ends_the_series(repo):
    # replicate 1 edits a tracked file, replicate 2 would restore it: the series stops after 1, tree_modified
    flip = [sys.executable, "-c", "import os, pathlib; p = pathlib.Path('src/resume.py'); "
            "t = p.read_text(); p.write_text(t + '#x\\n' if os.environ['MAESTRO_REPLICATE'] == '1' else t[:-3]); "
            "pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text('{\"m\": 1}')"]
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=flip,
                          extra_checks='outputs = true\nreproduce = {runs = 2}\n')
    drive(repo, run_id)
    (results,) = [json.loads(r[0]) for r in conn.execute("SELECT results FROM validations WHERE run_id=? AND passed"
                                                          " IS NOT NULL", (run_id,))]
    assert len(results[0]["replicates"]) == 1
    assert any(c["check"] is None and c["reason"] == "tree_modified" for c in results)


def test_a_timed_out_replicate_keeps_its_partial_log(repo):
    slow = [sys.executable, "-c", "import os, sys, time, pathlib; "
            "pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text('{\"m\": 1}'); "
            "print('started', os.environ['MAESTRO_REPLICATE'], flush=True); "
            "os.environ['MAESTRO_REPLICATE'] == '2' and time.sleep(30)"]
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}}, check=slow,
                          extra_checks='outputs = true\ntimeout_seconds = 2\nreproduce = {runs = 2}\n')
    drive(repo, run_id)
    c = json.loads(conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT NULL",
                                (run_id,)).fetchone()[0])[0]
    assert c["reason"] == "timeout" and c["replicate"] == 2
    assert b"started 2" in (repo.root / ".maestro" / "runs" / run_id / c["log"]).read_bytes()


def test_a_toml_date_in_reproduce_is_not_run(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "x = 1\n"}}},
                          extra_checks='outputs = true\nreproduce = {runs = 2, tolerance = {x = 2026-12-22}}\n')
    drive(repo, run_id)
    c = json.loads(conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT NULL",
                                (run_id,)).fetchone()[0])[0]
    assert c["status"] == "not_run" and "tolerance" in c["reason"]


def test_long_reproduction_evidence_is_compact():
    rows = [{"check": "a", "replicates": [{}], "reproduction": [{"metric": f"s{i}", "values": [i] * 20}
                                                                 for i in range(100)]}]
    assert "\n" not in reviews.checks_evidence(rows).rstrip("\n")
    assert reviews.checks_evidence([{"check": "a"}]) == json.dumps([{"check": "a"}], indent=2) + "\n"
