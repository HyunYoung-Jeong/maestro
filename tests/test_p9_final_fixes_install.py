"""Regression tests for the P9 install re-check (final round): interpreter isolation, the atomic
toolenv switch, fast-path verification, URL comparison, schema types, redaction, classification,
broken interpreters and relative pip paths. Offline, like test_p9_template."""

import importlib.util
import json
import os
import shutil
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from maestro import install
from test_p9_template import TEMPLATE, Derived, derive, deps_dir, offline_env, placeholder_pin, remote, run  # noqa: F401 (fixtures)

needs_template = pytest.mark.skipif(
    not (TEMPLATE / "dev" / "bootstrap").is_file(),
    reason=f"SKIPPED, bootstrap untested: no maestro-template checkout at {TEMPLATE} (set MAESTRO_TEMPLATE_DIR)")
QUOTED = "https://alice:CANARY'pw@host/x"  # the review's example: an apostrophe inside the userinfo


def bootstrap_module():
    path = TEMPLATE / "dev" / "bootstrap.py"
    path = path if path.is_file() else TEMPLATE / "dev" / "bootstrap"  # the pre-trampoline layout
    loader = SourceFileLoader("maestro_template_bootstrap", str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def site_packages(d: Derived, env="toolenv") -> Path:
    return next((d.root / ".maestro" / env / "lib").glob("python3*/site-packages"))


# --- item 7: the bootstrap interpreter itself runs isolated ------------------------------------------

@needs_template
def test_bootstrap_interpreter_ignores_pythonpath_and_the_dev_dir(tmp_path):
    root = tmp_path / "p"
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    placeholder_pin(root)
    marker = tmp_path / "ran"
    plant = f"import pathlib\npathlib.Path({str(marker)!r}).write_text(__name__)\n"
    pp = tmp_path / "pythonpath"
    pp.mkdir()
    (pp / "sitecustomize.py").write_text(plant)
    (root / "dev" / "venv.py").write_text(plant)  # would shadow the stdlib venv from the script's dir
    p = run([root / "dev" / "bootstrap"], root, check=False, env=offline_env(tmp_path, PYTHONPATH=str(pp)))
    assert p.returncode == 5, p.stderr  # the placeholder pin
    assert not marker.exists(), marker.read_text()


# --- item 9: atomic switch through a symlink -----------------------------------------------------------

@needs_template
def test_toolenv_switches_atomically_through_a_symlink(tmp_path, remote, deps_dir):
    import subprocess
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.bootstrap()
    link = d.root / ".maestro" / "toolenv"
    assert link.is_symlink() and link.resolve().parent.name == "toolenv.d"
    first = link.resolve()
    d.set_pin(*remote["v2"])
    proc = subprocess.Popen([d.root / "dev" / "bootstrap"], cwd=d.root, env=offline_env(deps_dir),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    seen = set()
    while proc.poll() is None:  # what dev/flow resolves at each moment: always a complete install
        target = Path(os.path.realpath(link))
        assert (target / "bin" / "python").exists(), target
        assert list(target.glob("lib/python3*/site-packages/maestro_runtime-*.dist-info")), target
        seen.add(target)
        time.sleep(0.01)
    assert proc.returncode == 0, proc.stderr.read()
    assert link.resolve() != first and not first.exists()  # the old target is pruned after the switch
    assert d.flow("doctor")["runtime"]["commit"] == remote["v2"][0]
    checkout = tmp_path / "maestro-dev"
    run(["git", "clone", "-q", remote["url"], checkout], tmp_path)
    d.bootstrap("--dev", checkout)
    dev = d.root / ".maestro" / "toolenv-dev"
    assert dev.is_symlink() and dev.resolve().parent.name == "toolenv-dev.d"


@needs_template
def test_a_broken_active_interpreter_is_recovered_from_an_older_verified_install(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.bootstrap()
    target = (d.root / ".maestro" / "toolenv").resolve()
    shutil.copytree(target, target.with_name("older-0"), symlinks=True)  # a verified earlier install
    py = target / "bin" / "python"
    py.unlink()
    py.write_text("not an interpreter")  # exists, not executable: exec raises PermissionError
    p = d.bootstrap(check=False)
    assert p.returncode == 0, p.stderr
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]


@needs_template
def test_usable_is_false_for_an_interpreter_that_cannot_start(tmp_path):
    bs = bootstrap_module()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_text("not an interpreter")
    assert bs.usable(tmp_path) is False


# --- item 13: the fast path imports every module and checks the installed files ------------------------

@needs_template
def test_fast_path_reinstalls_when_a_lazily_imported_module_or_a_file_is_missing(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.bootstrap()
    (site_packages(d) / "maestro" / "doctor.py").unlink()  # cli imports it lazily: --help still works
    p = d.bootstrap()
    assert "already installed" not in p.stderr
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]
    (site_packages(d) / "maestro" / "schemas" / "review-verdicts-v1.schema.json").unlink()  # data file
    p = d.bootstrap()
    assert "already installed" not in p.stderr
    assert (site_packages(d) / "maestro" / "schemas" / "review-verdicts-v1.schema.json").exists()


# --- item 14: URL comparison ------------------------------------------------------------------------------

def test_normalize_url_keeps_ssh_users_and_only_drops_http_credentials():
    n = install.normalize_url
    assert n("ssh://alice@host/~/maestro.git") != n("ssh://bob@host/~/maestro.git")
    assert n("alice@host:maestro.git") != n("bob@host:maestro.git")
    assert n("file:///r/maestro") != n("file:///r/maestro.git")
    assert n("https://example.org/r/maestro") != n("https://example.org/r/maestro.git")
    assert n("git+https://u:tok@github.com/o/maestro.git/?x=1#f") == n("https://github.com/o/maestro")
    assert n("file:///r/maestro/") == n("git+file:///r/maestro")


@needs_template
def test_bootstrap_carries_the_same_normalize_url_and_redact():
    import ast
    trees = [ast.parse(Path(install.__file__).read_text()),
             ast.parse(Path(bootstrap_module().__file__).read_text())]
    for fn in ("redact", "normalize_url"):
        a, b = ([ast.dump(n) for n in t.body if isinstance(n, ast.FunctionDef) and n.name == fn] for t in trees)
        assert a and a == b, fn


# --- item 15: schema types and kinds ------------------------------------------------------------------------

def pin_dir(tmp_path, rev="a" * 40, schemas="{brief = 2, plan = 3}"):
    (tmp_path / "orchestration").mkdir(exist_ok=True)
    (tmp_path / "orchestration" / "config.toml").write_text(
        f'[runtime]\ngit = "file:///r/maestro"\nrev = {rev}\nversion = "0.1.0"\nschemas = {schemas}\n')
    return tmp_path


def pin_origin():
    return {"source": "pin", "version": "0.1.0", "url": "file:///r/maestro", "commit": "a" * 40, "dev_override": None}


@pytest.mark.parametrize("schemas", ["{brief = 2.0, plan = 3.0}", "{brief = 2, plan = true}",
                                     "{brief = 2, plan = 3, extra = 1}"])
def test_doctor_requires_integer_versions_for_exactly_brief_and_plan(tmp_path, schemas):
    out = install.check_pin(pin_dir(tmp_path, rev=json.dumps("a" * 40), schemas=schemas), pin_origin())
    assert out["status"] == "invalid_pin", out


@needs_template
def test_bootstrap_rejects_unknown_schema_kinds(tmp_path, monkeypatch):
    bs = bootstrap_module()
    cfg = pin_dir(tmp_path, rev=json.dumps("a" * 40), schemas="{brief = 2, plan = 3, extra = 1}")
    monkeypatch.setattr(bs, "CONFIG", cfg / "orchestration" / "config.toml")
    with pytest.raises(bs.Fail) as e:
        bs.read_pin()
    assert e.value.kind == "pin" and "extra" in str(e.value)


# --- items 16, 17: redaction --------------------------------------------------------------------------------

def test_redaction_survives_quotes_and_nested_values(tmp_path, monkeypatch):
    assert "CANARY" not in install.redact(f"see {QUOTED} and '{QUOTED}'")
    for rev in (json.dumps(QUOTED), json.dumps([QUOTED]), "{x = [" + json.dumps(QUOTED) + "]}"):
        out = install.check_pin(pin_dir(tmp_path, rev=rev), pin_origin())
        assert out["status"] == "invalid_pin" and "CANARY" not in json.dumps(out), out

    class Dist:
        version = "0.1.0"

        def read_text(self, name):
            return json.dumps({"url": QUOTED, "vcs_info": {"vcs": "git", "commit_id": "a" * 40}})
    monkeypatch.setattr(install.metadata, "distribution", lambda name: Dist())
    install.origin.cache_clear()
    try:
        assert "CANARY" not in json.dumps(install.origin())
    finally:
        install.origin.cache_clear()


@needs_template
def test_bootstrap_redact_survives_quotes():
    assert "CANARY" not in bootstrap_module().redact(f"cannot read '{QUOTED}'")


# --- item 18: classification order -----------------------------------------------------------------------

@needs_template
@pytest.mark.parametrize("message", [
    "ssh_exchange_identification: read: Connection reset by peer\r\nfatal: Could not read from remote repository.",
    "ssh: connect to host h port 22: Connection refused\nfatal: Could not read from remote repository.",
    "ssh: connect to host h port 22: Operation timed out\nfatal: Could not read from remote repository.",
    "ssh: Could not resolve hostname h: nodename nor servname provided\nfatal: Could not read from remote repository.",
])
def test_connection_errors_win_over_the_generic_footer(message):
    assert bootstrap_module().classify(message) == "network"


# --- NEW :348, relative pip paths --------------------------------------------------------------------------

@needs_template
def test_relative_pip_paths_keep_their_meaning(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    shutil.copytree(deps_dir, d.root / "wheels")
    p = run([d.root / "dev" / "bootstrap"], d.root, check=False,
            env={**offline_env(deps_dir), "PIP_FIND_LINKS": "wheels"})
    assert p.returncode == 0, p.stderr
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]
