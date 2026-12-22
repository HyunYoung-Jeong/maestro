"""R3 (ADR-0025): the data registry. Checks read registered data by hash: a moved hash stops the check before it
runs, a check that changes its data fails, and a check that read private data never shows its log (or any
output body) to a model. Fake adapters at the model boundary; real checks, Git, packets and drive."""

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from maestro import MaestroError, data as registry, packets, reviews

from acceptance import drive, prompts, single

CANARY = "PRIVCANARY-7c1d0e"


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def register(repo, tmp_path, did="sample", sensitivity="public", content=b"1\n2\n3\n", path=None):
    f = path or tmp_path / f"{did}.csv"
    if content is not None:
        f.write_bytes(content)
    repo.write("orchestration/data.toml",
               f'[data.{did}]\npath = "{f}"\nsha256 = "{registry.digest(f)}"\nsensitivity = "{sensitivity}"\n')
    repo.commit("orchestration/data.toml", msg="data")
    return f


# reads MAESTRO_DATA_SAMPLE, writes the sum as a metric; prints the data (a log a model must never see if private)
SUM = [sys.executable, "-c", """
import json, os, pathlib
p = pathlib.Path(os.environ['MAESTRO_DATA_SAMPLE'])
text = p.read_text()
print(text)
nums = [float(x) for x in text.split() if x.replace('.', '').isdigit()]
pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'metrics.json').write_text(json.dumps({'total': sum(nums)}))
pathlib.Path(os.environ['MAESTRO_OUTPUT_DIR'], 'copy.txt').write_text(text)
fail = 'ok' not in pathlib.Path('src/resume.py').read_text()
raise SystemExit(1 if fail else 0)
"""]
USES = 'outputs = true\ndata = ["sample"]\n'


def _results(conn, run_id):
    return [json.loads(r[0]) for r in conn.execute("SELECT results FROM validations WHERE run_id=? AND passed IS NOT"
                                                   " NULL ORDER BY id", (run_id,))]


def _submit_with_data(repo, tmp_path, scen, check=SUM, **kw):
    def before(run_id):
        register(repo, tmp_path, **kw)
    return single(repo, scen, check=check, extra_checks=USES, before_submit=before)


def test_a_check_reads_registered_data_and_records_it(repo, tmp_path):
    run_id, conn = _submit_with_data(repo, tmp_path, {"claude_lead": {"write": {"src/resume.py": "ok = 1\n"}}})
    frozen = json.loads((repo.root / ".maestro" / "runs" / run_id / "data-v1.json").read_text())
    assert frozen["data"]["sample"]["sha256"] == sha(b"1\n2\n3\n")
    assert drive(repo, run_id)["state"] == "done"
    (c,) = _results(conn, run_id)[0]
    assert c["status"] == "passed" and c["metrics"] == {"total": 6.0}
    assert c["data"] == [{"id": "sample", "sha256": sha(b"1\n2\n3\n"), "sensitivity": "public"}]
    assert "private_data" not in c


def test_changed_data_stops_the_check_before_it_runs(repo, tmp_path):
    run_id, conn = _submit_with_data(repo, tmp_path, {"claude_lead": {"write": {"src/resume.py": "ok = 1\n"}}})
    (tmp_path / "sample.csv").write_bytes(b"1\n2\n4\n")
    out = drive(repo, run_id)
    assert out["state"] == "needs_decision"
    (c,) = _results(conn, run_id)[0]
    assert c["status"] == "not_run" and c["reason"] == "data_changed" and c["current"] == sha(b"1\n2\n4\n")
    assert not reviews._fixable([c])                        # an environment problem: a person decides
    assert not list((repo.root / ".maestro" / "runs" / run_id / "validations").rglob("*.log"))   # never ran


def test_a_check_that_changes_its_data_fails(repo, tmp_path):
    touch = [sys.executable, "-c", "import os, pathlib; p = pathlib.Path(os.environ['MAESTRO_DATA_SAMPLE']); "
                                   "p.write_text(p.read_text() + '9\\n')"]
    run_id, conn = _submit_with_data(repo, tmp_path, {"claude_lead": {"write": {"src/resume.py": "ok = 1\n"}}},
                                     check=touch)
    drive(repo, run_id)
    c = _results(conn, run_id)[0][0]
    assert c["status"] == "failed" and c["reason"] == "data_modified" and c["data_modified"] == ["sample"]


def test_private_data_never_reaches_a_model(repo, tmp_path):
    """The private file holds a canary (not configured as one: the rule itself must keep it out). The first
    candidate fails its check, so the lead's fix prompt carries the CHECKS finding: its log is withheld. The
    output copy of the data is never in a packet. Every prompt and packet of the run is searched."""
    scen = {"claude_lead#1": {"write": {"src/resume.py": "x = 1\n"}},
            "claude_lead#2": {"write": {"src/resume.py": "ok = 1\n"}}}
    run_id, conn = _submit_with_data(repo, tmp_path, scen, sensitivity="private",
                                     content=f"1\n2\n{CANARY}\n".encode())
    assert drive(repo, run_id)["state"] == "done"
    first, second = _results(conn, run_id)
    assert first[0]["private_data"] is True and first[0]["status"] == "failed"
    run_dir = repo.root / ".maestro" / "runs" / run_id
    # the data really was read and logged (so the test would catch a leak)
    assert any(CANARY in p.read_text() for p in (run_dir / "validations").rglob("*.log"))
    fix = prompts(repo, run_id)[1]
    assert "CHECKS" in fix and "the check read private data" in fix
    seen = [p for p in run_dir.rglob("*") if p.is_file() and "validations" not in p.relative_to(run_dir).parts]
    assert seen and not [str(p) for p in seen if CANARY.encode() in p.read_bytes()]
    assert second[0]["metrics"] == {"total": 3.0}           # metrics.json is the channel that remains


def test_submit_refuses_wrong_hash_unknown_id_and_tracked_private_data(repo, tmp_path):
    from acceptance import configure
    configure(repo, {}, check=SUM, extra_checks=USES)
    f = tmp_path / "sample.csv"
    f.write_bytes(b"1\n")
    plan = {"run_id": "r-x", "plan_version": 1, "integration": {"checks": ["resume_same_job"]}}
    cfg = reviews.config(repo.root)["checks"]
    with pytest.raises(MaestroError) as e:
        registry.snapshot(repo.root, plan, cfg)                # no registry: unknown id
    assert e.value.code == "invalid_plan"
    repo.write("orchestration/data.toml", f'[data.sample]\npath = "{f}"\nsha256 = "{"0" * 64}"\nsensitivity = "public"\n')
    with pytest.raises(MaestroError) as e:
        registry.snapshot(repo.root, plan, cfg)
    assert e.value.code == "data_changed"
    repo.write("data/sample.csv", "1\n")
    repo.commit("data/sample.csv", msg="tracked data")
    repo.write("orchestration/data.toml", f'[data.sample]\npath = "data/sample.csv"\nsha256 = "{sha(b"1" + bytes([10]))}"\n'
                                          'sensitivity = "private"\n')
    with pytest.raises(MaestroError) as e:
        registry.snapshot(repo.root, plan, cfg)
    assert e.value.code == "data_tracked"


def test_no_data_no_frozen_file(repo):
    run_id, _ = single(repo, {})
    assert not (repo.root / ".maestro" / "runs" / run_id / "data-v1.json").exists()


def test_a_candidate_touching_registered_data_blocks_the_review_packet(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "x.csv").write_text("1\n")
    b = packets._Builder("reviewer:R-1:initial", "codex", {}, "0" * 40, [])
    packets._candidate({"root": tmp_path, "commit": "c", "diff": "+1\n", "paths": ["data/x.csv", "src/a.py"],
                        "files": [], "data_paths": ["data"]}, 1, b, False)
    assert b.secrets == [{"path": "data/x.csv", "ref": "candidate:diff", "reason": "registered_data_in_diff"}]


def test_directory_digest_cache_and_links(tmp_path):
    d = tmp_path / "ds"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_text("a")
    (d / "sub" / "b.txt").write_text("b")
    cache = {}
    first = registry.digest(d, cache)
    assert len(cache) == 2 and registry.digest(d, cache) == first
    (d / "sub" / "b.txt").write_text("c")
    assert registry.digest(d, cache) != first
    os.symlink(d / "a.txt", d / "link.txt")
    with pytest.raises(MaestroError) as e:
        registry.digest(d)
    assert e.value.code == "data_unreadable"


@pytest.mark.parametrize("toml", ['[data.Bad]\npath="x"\nsha256="' + "0" * 64 + '"\nsensitivity="public"\n',
                                  '[data.a]\npath="x"\nsha256="abc"\nsensitivity="public"\n',
                                  '[data.a]\npath="x"\nsha256="' + "0" * 64 + '"\nsensitivity="secret"\n',
                                  '[data.a]\npath="x"\nsensitivity="public"\n', 'other = 1\n', '[data]\na = 1\n'])
def test_bad_registry_is_refused(tmp_path, toml):
    (tmp_path / "orchestration").mkdir()
    (tmp_path / "orchestration" / "data.toml").write_text(toml)
    with pytest.raises(MaestroError):
        registry.load(tmp_path)


def test_flow_data_prints_hashes(repo, tmp_path):
    f = register(repo, tmp_path)
    out = repo.flow("data")
    assert out["data"]["sample"]["matches"] is True and out["data"]["sample"]["current"] == sha(b"1\n2\n3\n")
    assert repo.flow("data", "--hash", str(f))["sha256"] == sha(b"1\n2\n3\n")
