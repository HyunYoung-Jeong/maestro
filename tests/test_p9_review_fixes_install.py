"""Regression tests for the P9 install review findings (dev/bootstrap, install.py, doctor).
Bootstrap tests need the maestro-template checkout (see test_p9_template.TEMPLATE); they skip
with a clear reason without it. Everything is offline: local `file://` runtime repos and wheels."""

import ast
import importlib.util
import fcntl
import json
import shutil
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from maestro import doctor, install, store
from test_p9_template import TEMPLATE, Derived, derive, deps_dir, git, remote, run  # noqa: F401 (fixtures)

needs_template = pytest.mark.skipif(
    not (TEMPLATE / "dev" / "bootstrap").is_file(),
    reason=f"SKIPPED, bootstrap untested: no maestro-template checkout at {TEMPLATE} (set MAESTRO_TEMPLATE_DIR)")
# dev/bootstrap is a sh trampoline into dev/bootstrap.py (final review, item 7)
BOOTSTRAP_PY = TEMPLATE / "dev" / "bootstrap.py"
SECRETS = ("SECRETB", "SECRETD", "SECRETT")
CRED_URL = "https://a:SECRETB@c:SECRETD@host/x?token=SECRETT#k"  # the review's shape, with findable values


def bootstrap_module():
    loader = SourceFileLoader("maestro_template_bootstrap", str(BOOTSTRAP_PY))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def no_secrets(text: str):
    assert not any(s in text for s in SECRETS), text


# --- redaction (install.py:31, bootstrap:72) ---------------------------------------------------------

def test_redact_removes_all_userinfo_and_query():
    out = install.redact(f"from {CRED_URL} and git+https://u:tok@h/r.git@abc#subdirectory=p")
    no_secrets(out)
    assert "tok" not in out and "https://***@host/x?***" in out and "git+https://***@h/r.git@abc#***" in out


@needs_template
def test_bootstrap_carries_an_identical_redact_and_normalize_url():
    tree = {"install": ast.parse((Path(install.__file__)).read_text()),
            "bootstrap": ast.parse(BOOTSTRAP_PY.read_text())}
    for fn in ("redact", "normalize_url"):
        dumps = {k: [ast.dump(n) for n in t.body if isinstance(n, ast.FunctionDef) and n.name == fn]
                 for k, t in tree.items()}
        assert dumps["install"] and dumps["install"] == dumps["bootstrap"], fn
    no_secrets(bootstrap_module().redact(CRED_URL))


class FakeDist:
    version = "0.1.0"

    def __init__(self, direct_url):
        self.direct_url = direct_url

    def read_text(self, name):
        return json.dumps(self.direct_url) if name == "direct_url.json" else None


def fake_pin_origin(monkeypatch, url, commit="a" * 40):
    monkeypatch.setattr(install.metadata, "distribution",
                        lambda name: FakeDist({"url": url, "vcs_info": {"vcs": "git", "commit_id": commit}}))
    install.origin.cache_clear()
    return install.origin()


def test_origin_doctor_and_events_never_show_url_credentials(monkeypatch, tmp_path):
    try:
        org = fake_pin_origin(monkeypatch, CRED_URL)
        no_secrets(json.dumps(org))
        root = tmp_path / "p"
        (root / "orchestration").mkdir(parents=True)
        (root / "orchestration" / "config.toml").write_text(
            f'[runtime]\ngit = "{CRED_URL}"\nrev = "{CRED_URL}"\nversion = "0.1.0"\nschemas = {{brief = 2, plan = 3}}\n')
        git(tmp_path, "init", "-q", str(root))
        rep = doctor.report(root)
        no_secrets(json.dumps(rep, default=str))
        assert rep["runtime_pin"]["problems"]  # the bad rev is reported, redacted
        conn = store.connect(tmp_path / "state")
        store.append_event(conn, "r-000000000000", "probe", {})
        no_secrets(conn.execute("SELECT payload FROM events").fetchone()[0])
    finally:
        install.origin.cache_clear()


# --- check_pin (install.py:96, :111, :117) ------------------------------------------------------------

def pin_dir(tmp_path, git_url="file:///r/maestro", rev="a" * 40, schemas="{brief = 2, plan = 3}"):
    (tmp_path / "orchestration").mkdir(exist_ok=True)
    (tmp_path / "orchestration" / "config.toml").write_text(
        f'[runtime]\ngit = "{git_url}"\nrev = "{rev}"\nversion = "0.1.0"\nschemas = {schemas}\n')
    return tmp_path


def pin_origin(url="file:///r/maestro"):
    return {"source": "pin", "version": "0.1.0", "url": url, "commit": "a" * 40, "dev_override": None}


def test_check_pin_compares_the_installed_url_with_the_pin_git(tmp_path):
    assert install.check_pin(pin_dir(tmp_path), pin_origin())["status"] == "ok"
    same = install.check_pin(pin_dir(tmp_path, "git+file:///r/maestro/"), pin_origin())
    assert same["status"] == "ok"
    other = install.check_pin(pin_dir(tmp_path, "file:///other/maestro"), pin_origin())
    assert other["status"] == "mismatch" and any("installed from" in p for p in other["problems"])
    (tmp_path / "orchestration" / "config.toml").write_text(
        '[runtime]\nrev = "' + "a" * 40 + '"\nversion = "0.1.0"\nschemas = {brief = 2, plan = 3}\n')
    assert install.check_pin(tmp_path, pin_origin())["status"] != "ok"


def test_check_pin_never_puts_unredacted_pin_values_in_messages(tmp_path):
    out = install.check_pin(pin_dir(tmp_path, rev=CRED_URL), pin_origin())
    assert out["problems"]
    no_secrets(json.dumps(out))


def test_doctor_reports_an_incomplete_schema_declaration_as_an_error(tmp_path):
    out = install.check_pin(pin_dir(tmp_path, schemas="{brief = 2}"), pin_origin())
    assert out["status"] == "invalid_pin" and any("plan" in p and "missing" in p for p in out["problems"])


# --- error classification (bootstrap:168) --------------------------------------------------------------

@needs_template
@pytest.mark.parametrize("message, kind", [
    ("ssh: connect to host git.example port 22: No route to host", "network"),
    ("fatal: unable to access 'https://h/r/': Could not resolve host: h", "network"),
    ("fatal: Authentication failed for 'https://h/r/'", "permission"),
    ("remote: Repository not found.", "permission"),
    ("git@h: Permission denied (publickey).", "permission"),
    ("fatal: something nobody has seen before", "other"),
])
def test_bootstrap_classifies_only_recognised_messages(monkeypatch, message, kind):
    bs = bootstrap_module()
    monkeypatch.setattr(bs, "run", lambda argv: (128, message))
    for call in (lambda: bs.check_access("https://h/r"), lambda: bs.pip_install(Path("/x"), [], "ctx")):
        with pytest.raises(bs.Fail) as e:
            call()
        assert e.value.kind == kind, (message, call)


# --- install behaviour (needs the template + local runtime repos) --------------------------------------

def site_packages(d: Derived, env="toolenv") -> Path:
    return next((d.root / ".maestro" / env / "lib").glob("python3*/site-packages"))


@needs_template
def test_bootstrap_output_never_shows_url_credentials(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.config(f'git = "{remote["url"]}"', f'git = "{CRED_URL}"')
    p = d.bootstrap(check=False, GIT_CONFIG_COUNT="1",
                    GIT_CONFIG_KEY_0=f"url.{(tmp_path / 'missing').as_uri()}/.insteadOf",
                    GIT_CONFIG_VALUE_0="https://a:SECRETB@c:SECRETD@host/")
    assert p.returncode != 0
    no_secrets(p.stdout + p.stderr)


@needs_template
def test_pip_runs_isolated_from_project_code(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    marker = tmp_path / "project-code-ran"
    plant = f"import pathlib, sys\nif '.maestro' in sys.prefix:\n    pathlib.Path({str(marker)!r}).write_text(__name__)\n"
    (d.root / "pip.py").write_text(plant)  # shadows pip for `python -m pip` run from the project root
    pp = tmp_path / "pythonpath"
    pp.mkdir()
    (pp / "sitecustomize.py").write_text(plant)
    d.bootstrap(PYTHONPATH=str(pp), PIP_NO_DEPS="1")
    assert not marker.exists(), marker.read_text()
    d.flow("doctor")  # PIP_NO_DEPS was dropped: the dependencies are installed


@needs_template
def test_fast_path_reinstalls_a_runtime_that_does_not_import(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.bootstrap()
    shutil.rmtree(site_packages(d) / "maestro")  # dist-info left behind
    p = d.bootstrap()
    assert "already installed" not in p.stderr
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]


@needs_template
def test_bootstrap_rejects_a_schema_pin_the_runtime_cannot_read(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.config("schemas = {brief = 2, plan = 3}", "schemas = {brief = 2, plan = 99}")
    p = d.bootstrap(check=False)
    assert p.returncode == 5 and "plan schema v99" in p.stderr
    d.config("schemas = {brief = 2, plan = 99}", "schemas = {brief = 2}")
    p = d.bootstrap(check=False)
    assert p.returncode == 5 and "schemas" in p.stderr


@needs_template
def test_interrupted_upgrade_keeps_the_last_working_release(tmp_path, remote, deps_dir):
    import signal
    from test_p9_template import offline_env
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.bootstrap()
    d.set_pin(*remote["v2"])
    proc = subprocess.Popen([d.root / "dev" / "bootstrap"], cwd=d.root, env=offline_env(deps_dir),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    while proc.poll() is None and not list((d.root / ".maestro").glob("toolenv.d/*.new/bin/python")):
        time.sleep(0.01)
    proc.send_signal(signal.SIGKILL)  # killed while the v2 venv is half built
    proc.wait()
    d.set_pin("f" * 40, remote["v2"][1])  # the retry's build fails (unknown rev)
    p = d.bootstrap(check=False)
    assert p.returncode == 5, p.stderr
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]
    assert not list((d.root / ".maestro").glob("toolenv.d/*.new"))


@needs_template
def test_bootstraps_are_serialised_by_a_lock(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    (d.root / ".maestro").mkdir()
    with open(d.root / ".maestro" / "bootstrap.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        from test_p9_template import offline_env
        proc = subprocess.Popen([d.root / "dev" / "bootstrap"], cwd=d.root,
                                env=offline_env(deps_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(3)
        waiting = proc.poll() is None
        built = list((d.root / ".maestro").glob("toolenv*"))
        fcntl.flock(lock, fcntl.LOCK_UN)
    out, err = proc.communicate(timeout=300)
    assert waiting and built == [], (built, err)
    assert proc.returncode == 0, err
    assert d.flow("doctor")["runtime"]["commit"] == remote["v1"][0]


@needs_template
def test_flow_never_sees_a_venv_that_is_still_being_built(tmp_path, remote, deps_dir):
    from test_p9_template import offline_env
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    env = d.root / ".maestro" / "toolenv"
    proc = subprocess.Popen([d.root / "dev" / "bootstrap"], cwd=d.root,
                            env=offline_env(deps_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    unverified = []
    while proc.poll() is None:  # what dev/flow would pick at each moment of the install
        if (env / "bin" / "python").exists() and not list(env.glob("lib/python3*/site-packages/maestro_runtime-*")):
            unverified.append(time.monotonic())
        time.sleep(0.02)
    assert proc.returncode == 0, proc.stderr.read()
    assert unverified == []


@needs_template
def test_release_keeps_the_override_when_the_pin_is_invalid(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    checkout = tmp_path / "maestro-dev"
    run(["git", "clone", "-q", remote["url"], checkout], tmp_path)
    d.bootstrap("--dev", checkout)
    d.config(f'rev = "{remote["v1"][0]}"', 'rev = "' + "0" * 40 + '"')
    p = d.bootstrap("--release", check=False)
    assert p.returncode == 5
    assert (d.root / ".maestro" / "toolenv-dev").exists() and d.flow("doctor")["runtime"]["source"] == "dev"


@needs_template
def test_release_fails_when_the_override_cannot_be_removed(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    checkout = tmp_path / "maestro-dev"
    run(["git", "clone", "-q", remote["url"], checkout], tmp_path)
    d.bootstrap()
    d.bootstrap("--dev", checkout)
    state = d.root / ".maestro"
    state.chmod(0o555)  # entries in .maestro cannot be removed
    try:
        p = d.bootstrap("--release", check=False)
    finally:
        state.chmod(0o755)
    assert p.returncode != 0 and "could not remove the dev override" in p.stderr


@needs_template
def test_failed_dev_replacement_keeps_the_previous_override(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    checkout = tmp_path / "maestro-dev"
    run(["git", "clone", "-q", remote["url"], checkout], tmp_path)
    d.bootstrap("--dev", checkout)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pyproject.toml").write_text("[project]\nname = 'x'\n")  # no build backend, no packages/
    p = d.bootstrap("--dev", broken, check=False)
    assert p.returncode != 0
    assert d.flow("doctor")["runtime"]["path"] == str(checkout.resolve())


def test_check_pin_reports_a_declared_extra_that_is_not_installed(tmp_path, monkeypatch):  # F-17
    real = install.metadata.distribution

    def dist(name):
        if name == "slack_sdk":
            raise install.metadata.PackageNotFoundError(name)
        return real(name)
    monkeypatch.setattr(install.metadata, "distribution", dist)
    cfg = pin_dir(tmp_path) / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + 'extras = ["slack"]\n')
    out = install.check_pin(tmp_path, pin_origin())
    assert out["status"] == "mismatch" and any("slack_sdk" in p and "./dev/bootstrap" in p for p in out["problems"])
    cfg.write_text(cfg.read_text().replace('["slack"]', '"slack"'))
    assert install.check_pin(tmp_path, pin_origin())["status"] == "invalid_pin"
