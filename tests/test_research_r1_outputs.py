"""R1 (ADR-0022): a check with `outputs = true` gets MAESTRO_OUTPUT_DIR outside the checkout; its files
are hashed into the check result, its metrics.json is validated and recorded, and the reviewer sees the
numbers in evidence/checks.json. Fake adapters at the model boundary; real checks, Git and drive."""

import hashlib
import json
import os
import sys

from maestro import packets, reviews, specialists

from acceptance import drive, prompts, single

# Writes metrics.json and a small binary "figure"; metrics depend on src/resume.py so a fix can change them.
WRITE = [sys.executable, "-c", """
import json, os, pathlib
out = pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'])
src = pathlib.Path('src/resume.py').read_text()
m = {'rmse': 0.125, 'n': 40, 'seed': 7, 'platform': 'canary'} if 'ok' in src else {'bad.name': 1}
(out / 'metrics.json').write_text(json.dumps(m))
(out / 'figs').mkdir()
(out / 'figs' / 'fit.png').write_bytes(bytes(range(256)))
"""]
OUTPUTS = "outputs = true\n"


def _validations(conn, run_id):
    return [json.loads(r[0]) for r in conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT"
                                                   " NULL ORDER BY id", (run_id,))]


def test_outputs_hashed_metrics_recorded_and_shown_to_the_reviewer(repo):
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "ok = 1\n"}}}, check=WRITE,
                          extra_checks=OUTPUTS)
    out = drive(repo, run_id)
    assert out["state"] == "done", out
    (res,) = _validations(conn, run_id)[-1][:1]
    assert res["status"] == "passed" and res["metrics"] == {"rmse": 0.125, "n": 40, "seed": 7, "platform": "canary"}
    run_dir = repo.root / ".maestro" / "runs" / run_id
    out_dir = run_dir / res["outputs_dir"]
    assert out_dir.is_dir() and not any(p.name.startswith("tree-") for p in out_dir.parents)
    by_path = {o["path"]: o for o in res["outputs"]}
    assert set(by_path) == {"metrics.json", "figs/fit.png"}
    png = by_path["figs/fit.png"]
    assert png["bytes"] == 256 and png["sha256"] == hashlib.sha256(bytes(range(256))).hexdigest()
    assert not any(c.get("reason") == "tree_modified" for c in _validations(conn, run_id)[-1])
    # the reviewer's packet carries the numbers and the output list (names, hashes), never the binary body
    pid = conn.execute("SELECT packet_id FROM review_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
    pk = packets.load_packet(conn, repo.root, run_id, pid)
    ev = next(i for i in pk["items"] if i["path"] == "evidence/checks.json")
    shown = json.loads(ev["content"])[0]
    assert shown["metrics"]["rmse"] == 0.125 and {"path": "figs/fit.png", "sha256": png["sha256"], "bytes": 256} \
        in shown["outputs"]
    assert not any(i["path"].endswith(".png") for i in pk["items"])
    # a restart reuses the record: no new check run, no new output dir
    n_dirs = len(list((run_dir / "validations").glob("*/*-out")))
    assert drive(repo, run_id)["state"] == "done" and len(list((run_dir / "validations").glob("*/*-out"))) == n_dirs
    # result.md shows the metrics of the final validation
    assert '"rmse": 0.125' in (run_dir / "result.md").read_text("utf-8")


def test_invalid_metrics_fail_the_check_and_the_lead_fixes_them(repo):
    scen = {"claude_lead#1": {"write": {"src/resume.py": "x = 1\n"}},
            "claude_lead#2": {"write": {"src/resume.py": "ok = 1\n"}}}
    run_id, conn = single(repo, scen, check=WRITE, extra_checks=OUTPUTS)
    out = drive(repo, run_id)
    assert out["state"] == "done", out
    first, second = _validations(conn, run_id)
    assert first[0]["status"] == "failed" and first[0]["reason"] == "invalid_metrics" and first[0]["exit_code"] == 0
    assert "bad.name" in first[0]["metrics_problem"] and "metrics" not in first[0]
    assert reviews._fixable(first) and second[0]["status"] == "passed"
    fix = prompts(repo, run_id)[1]
    assert "invalid_metrics" in fix and "bad.name" in fix


def test_without_outputs_nothing_changes(repo):
    # the check fails if the runtime set MAESTRO_OUTPUT_DIR; the result has no output keys
    check = [sys.executable, "-c", "import os, sys; sys.exit('MAESTRO_OUTPUT_DIR' in os.environ)"]
    run_id, conn = single(repo, {"claude_lead": {"write": {"src/resume.py": "ok = 1\n"}}}, check=check)
    assert drive(repo, run_id)["state"] == "done"
    (res,) = _validations(conn, run_id)[0]
    assert res["status"] == "passed" and not {"outputs", "outputs_dir", "metrics", "metrics_problem"} & set(res)


def test_outputs_must_be_a_boolean(repo, tmp_path):
    tree = tmp_path / "t"
    tree.mkdir()
    cand = {"candidate_id": "c1", "candidate_sha": "0" * 40}
    from maestro.context import git
    git(tree, "init", "-q")
    git(tree, "commit", "-q", "--allow-empty", "-m", "x")
    cand["candidate_sha"] = git(tree, "rev-parse", "HEAD").strip()
    (repo.root / ".maestro" / "runs" / "r-x" / "validations" / "c1").mkdir(parents=True)
    res = reviews._run_checks(repo.root, "r-x", cand, ["k"], tree,
                              {"k": {"command": [sys.executable, "-c", "pass"], "outputs": "yes"}})
    assert res[0]["status"] == "not_run" and "outputs" in res[0]["reason"]


def test_collect_outputs_skips_links_and_validates(tmp_path):
    run_dir = tmp_path / "run"
    out = run_dir / "o"
    out.mkdir(parents=True)
    secret = tmp_path / "secret.json"
    secret.write_text('{"token": "x"}')
    os.symlink(secret, out / "metrics.json")
    os.symlink(secret, out / "link.txt")
    rec = reviews.collect_outputs(out, run_dir)
    assert rec == {"outputs_dir": "o", "outputs": []}       # links are neither hashed nor read
    (out / "metrics.json").unlink()
    (out / "metrics.json").write_text('{"a": NaN}')
    assert "not a number" in reviews.collect_outputs(out, run_dir)["metrics_problem"]
    (out / "metrics.json").write_text("[1, 2]")
    assert "object" in reviews.collect_outputs(out, run_dir)["metrics_problem"]


def test_metrics_schema():
    ok = {"rmse": 0.1, "n": 3, "lock_sha256": "ab" * 32, "_x": -1}
    assert reviews.metrics_problem(ok) is None
    for bad in ({"a": True}, {"a": [1]}, {"a": None}, {"a.b": 1}, {"1a": 1}, {"a": float("inf")},
                {"a": "x" * 201}, {f"m{i}": i for i in range(201)}):
        assert reviews.metrics_problem(bad), bad


def test_a_document_can_cite_a_metric_by_key_path():
    """§7 item 3: the `task:<T>` evidence input of a document job holds the validation results; a claim
    cites a metric as validation.results.<i>.metrics.<name> (metric names cannot contain dots)."""
    evidence = json.dumps({"task_id": "T-1", "validation": {"passed": True, "results": [
        {"check": "analysis", "status": "passed", "metrics": {"rmse": 0.125, "platform": "canary"}}]}})
    assert specialists.section_text(evidence, "validation.results.0.metrics.rmse") == "0.125"
    assert specialists.section_text(evidence, "validation.results.0.metrics.platform") == "canary"
    assert specialists.section_text(evidence, "validation.results.0.metrics.missing") is None
