"""P9 "package upgrade" acceptance, offline (fake remote): the maestro-template's dev/bootstrap and
dev/flow against local `file://` runtime repos.

Offline build (ADR-0010): the "remote" is a copy of this maestro working tree whose three
pyproject.toml files use a stdlib in-tree PEP 517 backend (BACKEND below, `requires = []`), so
pip's build isolation installs nothing. PIP_NO_INDEX=1 forbids any index access, and PIP_FIND_LINKS
points at wheels of PyYAML and fastjsonschema repacked from this interpreter's installed copies
(`deps_dir`), so pip resolves the real dependencies offline. The real setuptools build from GitHub
is scripts/p9/package_upgrade_real.py.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import install

MAESTRO = Path(__file__).resolve().parents[1]
# dev/bootstrap and dev/flow live only in the maestro-template repo (ADR-0001 D1); they are not copied here
TEMPLATE = Path(os.environ.get("MAESTRO_TEMPLATE_DIR") or MAESTRO.parent / "maestro-template")
SET_PIN = MAESTRO / "scripts" / "p9" / "set_pin.py"
pytestmark = pytest.mark.skipif(
    not (TEMPLATE / "dev" / "bootstrap").is_file(),
    reason=f"SKIPPED, bootstrap untested: no maestro-template checkout at {TEMPLATE}. Clone "
           "https://github.com/HyunYoung-Jeong/maestro-template there or set MAESTRO_TEMPLATE_DIR")

BACKEND = '''"""Test-only stdlib PEP 517 backend: a pure wheel of src/, or an editable .pth to src/."""
import base64, hashlib, tomllib, zipfile
from pathlib import Path


def _project():
    return tomllib.loads(Path("pyproject.toml").read_text("utf-8"))["project"]


def get_requires_for_build_wheel(config_settings=None):
    return []


get_requires_for_build_editable = get_requires_for_build_wheel


def _wheel(directory, files):
    p = _project()
    stem = f"{p['name'].replace('-', '_')}-{p['version']}"
    info = f"{stem}.dist-info"
    files[f"{info}/METADATA"] = (f"Metadata-Version: 2.1\\nName: {p['name']}\\nVersion: {p['version']}\\n"
                                 + "".join(f"Requires-Dist: {d}\\n" for d in p.get("dependencies", []))
                                 + "".join(f"Provides-Extra: {x}\\n" + "".join(f'Requires-Dist: {d}; extra == "{x}"\\n'
                                                                            for d in ds)
                                           for x, ds in p.get("optional-dependencies", {}).items())).encode()
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\\nGenerator: maestro-test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
    name, record = f"{stem}-py3-none-any.whl", []
    with zipfile.ZipFile(Path(directory) / name, "w") as z:
        for arc, data in files.items():
            z.writestr(arc, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record.append(f"{arc},sha256={digest},{len(data)}")
        z.writestr(f"{info}/RECORD", "\\n".join([*record, f"{info}/RECORD,,"]) + "\\n")
    return name


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    src = Path("src")
    return _wheel(wheel_directory, {f.relative_to(src).as_posix(): f.read_bytes() for f in sorted(src.rglob("*"))
                                    if f.is_file() and "__pycache__" not in f.parts})


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    p = _project()
    return _wheel(wheel_directory, {f"__editable__.{p['name'].replace('-', '_')}.pth":
                                    f"{Path('src').resolve()}\\n".encode()})
'''
PROJECTS = ("", "packages/memory-interface", "packages/semantic-memory")


def run(argv, cwd, check=True, env=None):
    p = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        raise AssertionError(f"{argv} -> {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def git(root, *args):
    return run(["git", "-C", root, *args], root).stdout.strip()


@pytest.fixture(scope="module")
def remote(tmp_path_factory):
    """A runtime repo made from this working tree, with commits v1 (as is) and v2 (version 9.9.9)."""
    src = tmp_path_factory.mktemp("remote") / "maestro"
    listed = run(["git", "ls-files", "-co", "--exclude-standard", "-z"], MAESTRO).stdout.split("\0")
    for rel in filter(None, listed):  # git-ignored files (private specs, .venv) are never copied
        if (MAESTRO / rel).is_file():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(MAESTRO / rel, src / rel)
    for sub in PROJECTS:
        pp = src / sub / "pyproject.toml"
        text, n = re.subn(r'requires = \["setuptools[^"]*"\]\nbuild-backend = "setuptools.build_meta"',
                          'requires = []\nbuild-backend = "backend"\nbackend-path = ["_build"]', pp.read_text())
        assert n == 1, pp
        pp.write_text(text)
        (src / sub / "_build").mkdir()
        (src / sub / "_build" / "backend.py").write_text(BACKEND)
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    run(["git", "init", "-q", "-b", "main"], src)
    run(["git", "add", "-A"], src)
    run(["git", "commit", "-q", "-m", "v1"], src, env=env)
    v1 = git(src, "rev-parse", "HEAD")
    pp = src / "pyproject.toml"
    cur = re.search(r'^version = "([^"]+)"$', pp.read_text(), re.M).group(1)  # the runtime's own version
    pp.write_text(pp.read_text().replace(f'version = "{cur}"', 'version = "9.9.9"', 1))
    run(["git", "commit", "-q", "-am", "v2"], src, env=env)
    return {"path": src, "url": src.as_uri(), "v1": (v1, cur), "v2": (git(src, "rev-parse", "HEAD"), "9.9.9")}


def make_wheel(directory: Path, name: str, version: str, files: dict, requires=()) -> Path:
    """A py3-none-any wheel (enough for pip; the test never ships it)."""
    import base64
    import hashlib
    import zipfile
    stem = f"{re.sub(r'[-_.]+', '_', name)}-{version}"
    info = f"{stem}.dist-info"
    files = {**files, f"{info}/METADATA": (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                           + "".join(f"Requires-Dist: {r}\n" for r in requires)).encode(),
             f"{info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: maestro-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    path, record = directory / f"{stem}-py3-none-any.whl", []
    with zipfile.ZipFile(path, "w") as z:
        for arc, data in files.items():
            z.writestr(arc, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record.append(f"{arc},sha256={digest},{len(data)}")
        z.writestr(f"{info}/RECORD", "\n".join([*record, f"{info}/RECORD,,"]) + "\n")
    return path


@pytest.fixture(scope="module")
def deps_dir(tmp_path_factory):
    """Wheels of the runtime's only dependencies, repacked from this interpreter's installed files."""
    from importlib import metadata
    d = tmp_path_factory.mktemp("wheels")
    for name in ("PyYAML", "fastjsonschema", "slack_sdk"):  # slack_sdk: the [slack] extra (optional here)
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            if name == "slack_sdk":
                continue  # only the extras test needs it, and it skips without it
            raise
        files = {f.as_posix(): Path(dist.locate_file(f)).read_bytes() for f in dist.files
                 if ".dist-info" not in f.as_posix() and "__pycache__" not in f.parts
                 and not f.as_posix().startswith("..") and Path(dist.locate_file(f)).is_file()}
        make_wheel(d, dist.metadata["Name"], dist.version, files)
    return d


_SHIM = None


def offline_env(deps: Path, **extra):
    """dev/bootstrap runs `python3` from PATH: point that at this interpreter's base Python."""
    global _SHIM
    if _SHIM is None:
        import tempfile
        _SHIM = Path(tempfile.mkdtemp(prefix="maestro-python3-"))
        shim = _SHIM / "python3"  # a wrapper, not a symlink: venv derives `home` from the invoked path
        shim.write_text(f'#!/bin/sh\nexec "{getattr(sys, "_base_executable", sys.executable)}" "$@"\n')
        shim.chmod(0o755)
    return {**os.environ, "PATH": f"{_SHIM}{os.pathsep}{os.environ.get('PATH', '')}",
            "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(deps), **extra}


class Derived:
    def __init__(self, root: Path, deps: Path):
        self.root, self.deps = root, deps

    def bootstrap(self, *args, check=True, **env):
        return run([self.root / "dev" / "bootstrap", *args], self.root, check=check,
                   env=offline_env(self.deps, **env))

    def flow(self, *args, ok=True):
        p = run([self.root / "dev" / "flow", *args], self.root, check=False)
        out = json.loads(p.stdout)
        assert out["ok"] is ok, (p.stdout, p.stderr)
        return out

    def set_pin(self, rev, version, commit=True):
        run([sys.executable, SET_PIN, self.root, "--rev", rev, "--version", version], self.root)
        if commit:
            git(self.root, "commit", "-q", "-am", f"pin {version}")

    def config(self, old, new):
        path = self.root / "orchestration" / "config.toml"
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new, 1))

    def product(self):
        return {rel: (self.root / rel).read_bytes() for rel in ("pyproject.toml", "tests/test_app.py", "src/app.py")}


def derive(tmp_path, name, remote, deps, pin):
    root = tmp_path / name
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "1.0.0"\n')
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text(f"NAME = {name!r}\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_app():\n    assert True\n")
    d = Derived(root, deps)
    d.set_pin(*remote[pin], commit=False)
    d.config('git = "https://github.com/HyunYoung-Jeong/maestro.git"', f'git = "{remote["url"]}"')
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "from template")
    return d


def origin(d: Derived) -> dict:
    return d.flow("doctor")["runtime"]


def test_flow_doctor_without_install_prints_install_command(tmp_path):
    root = tmp_path / "p"
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    p = run([root / "dev" / "flow", "doctor"], root, check=False)
    assert p.returncode == 1
    assert json.loads(p.stdout)["error"]["install_command"] == "./dev/bootstrap"
    assert "./dev/bootstrap" in p.stderr



def placeholder_pin(root):
    """Reset a copied template's pin to the all-zeros placeholder (the real template is pinned)."""
    cfg = root / "orchestration" / "config.toml"
    cfg.write_text(re.sub(r'^rev = "[0-9a-f]{40}"', 'rev = "' + "0" * 40 + '"', cfg.read_text(), count=1, flags=re.M))


def test_placeholder_pin_is_a_pin_error(tmp_path):
    root = tmp_path / "p"
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    placeholder_pin(root)
    p = run([root / "dev" / "bootstrap"], root, check=False, env=offline_env(tmp_path))
    assert p.returncode == 5 and "pin error" in p.stderr and "40-hex" in p.stderr
    assert not (root / ".maestro" / "toolenv").exists()


def test_unreadable_url_is_a_permission_error_without_credentials(tmp_path, remote, deps_dir):
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    secret = "canary-token-9f2c"
    # git rewrites the credentialed URL to a repository that does not exist: no network involved
    url = f"https://maestro-test:{secret}@example.invalid/private/maestro.git"
    d.config(f'git = "{remote["url"]}"', f'git = "{url}"')
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{(tmp_path / 'missing').as_uri()}/.insteadOf",
           "GIT_CONFIG_VALUE_0": "https://maestro-test:" + secret + "@example.invalid/"}
    p = d.bootstrap(check=False, **env)
    assert p.returncode == 3, p.stderr
    assert "permission error" in p.stderr and "git ls-remote" in p.stderr
    assert secret not in p.stdout + p.stderr and "***@example.invalid" in p.stderr
    # the runtime-side redaction used for origins and doctor output
    assert install.redact(f"see {url} now") == "see https://***@example.invalid/private/maestro.git now"


def test_package_upgrade_acceptance(tmp_path, remote, deps_dir):
    (v1, ver1), (v2, ver2) = remote["v1"], remote["v2"]
    a = derive(tmp_path, "app", remote, deps_dir, "v1")  # small app
    b = derive(tmp_path, "lab", remote, deps_dir, "v2")  # small numeric experiment
    a.bootstrap()
    b.bootstrap()
    for d, sha, ver in ((a, v1, ver1), (b, v2, ver2)):
        doc = d.flow("doctor")
        assert doc["runtime"] | {"url": None, "url_sha256": None} == {
            "source": "pin", "version": ver, "commit": sha, "url": None, "url_sha256": None, "dev_override": None}
        assert doc["runtime_pin"]["status"] == "ok" and doc["runtime_pin"]["problems"] == []
        assert doc["dev_override"] is None and doc["config"]["adapters_mode"] == "fake"
    products = {d: d.product() for d in (a, b)}
    again = a.bootstrap()  # idempotent: nothing reinstalled
    assert "already installed" in again.stderr

    # upgrade A, then roll it back; B keeps its own version throughout
    a.set_pin(v2, ver2)
    a.bootstrap()
    assert origin(a)["commit"] == v2 and origin(a)["version"] == ver2
    assert origin(b)["commit"] == v2
    a.set_pin(v1, ver1)
    a.bootstrap()
    assert origin(a)["commit"] == v1 and origin(a)["version"] == ver1
    assert origin(b) | {"url": None, "url_sha256": None} == {"source": "pin", "version": ver2, "commit": v2,
                                                             "url": None, "url_sha256": None,
                                         "dev_override": None}
    for d in (a, b):
        assert d.product() == products[d]
        assert git(d.root, "status", "--porcelain") == ""  # .maestro/ is ignored, nothing else changed

    # doctor diagnoses a wrong pin / version / schema combination
    a.set_pin(v2, ver1, commit=False)
    probs = a.flow("doctor")["runtime_pin"]
    assert probs["status"] == "mismatch" and any(f"installed commit {v1} != pin rev {v2}" in p for p in probs["problems"])
    a.set_pin(v1, "0.9.9", commit=False)
    probs = a.flow("doctor")["runtime_pin"]["problems"]
    assert any(f"installed version {ver1} != pin version 0.9.9" in p for p in probs)
    git(a.root, "checkout", "--", "orchestration/config.toml")
    a.config("schemas = {brief = 2, plan = 3}", "schemas = {brief = 1, plan = 3}")
    probs = a.flow("doctor")["runtime_pin"]["problems"]
    assert len(probs) == 1 and "schema brief v1 is not supported" in probs[0] and "migrate" in probs[0]
    git(a.root, "checkout", "--", "orchestration/config.toml")

    # bootstrap refuses a rev whose version is not the pinned one, and keeps the previous install
    a.set_pin(v1, "0.9.9", commit=False)
    p = a.bootstrap(check=False)
    assert p.returncode == 5 and "pin error" in p.stderr and "previous install was kept" in p.stderr
    git(a.root, "checkout", "--", "orchestration/config.toml")
    assert origin(a)["commit"] == v1 and a.flow("doctor")["runtime_pin"]["status"] == "ok"

    # --dev: an editable checkout; source edits show without a reinstall; the pin is unchanged
    checkout = tmp_path / "maestro-dev"
    run(["git", "clone", "-q", remote["url"], checkout], tmp_path)
    config_before = (a.root / "orchestration" / "config.toml").read_bytes()
    a.bootstrap("--dev", checkout)
    assert (a.root / "orchestration" / "config.toml").read_bytes() == config_before
    doc = a.flow("doctor")
    line = f"dev override: {checkout.resolve()} @ {v2}"
    assert doc["runtime"]["source"] == "dev" and doc["runtime"]["dirty"] is False
    assert doc["dev_override"] == line and doc["runtime_pin"]["status"] == "dev_override"
    with (checkout / "src" / "maestro" / "doctor.py").open("a") as f:
        f.write("\n_report = report\n\n\ndef report(*a, **k):\n    return {**_report(*a, **k), 'dev_edit': 1}\n")
    doc = a.flow("doctor")
    assert doc["dev_edit"] == 1 and doc["dev_override"] == line + ", dirty"
    run_id = a.flow("new", "--topic", "upgrade")["run_id"]
    with sqlite3.connect(a.root / ".maestro" / "state.sqlite3") as db:
        payloads = [json.loads(r[0]) for r in db.execute("SELECT payload FROM events WHERE run_id=?", (run_id,))]
    assert payloads and all(p["runtime"]["dev_override"] == line + ", dirty" for p in payloads)
    assert a.flow("status", run_id)["runtime"]["dev_override"] == line + ", dirty"

    # --release: back to the pin install (A is on v1 again)
    a.bootstrap("--release")
    assert not (a.root / ".maestro" / "toolenv-dev").exists()
    doc = a.flow("doctor")
    assert doc["runtime"]["source"] == "pin" and doc["runtime"]["commit"] == v1 and doc["dev_override"] is None

    # MAESTRO_RUNTIME_DEV selects the same override; --release still wins over it
    a.bootstrap(MAESTRO_RUNTIME_DEV=str(checkout))
    assert origin(a)["source"] == "dev"
    a.bootstrap("--release", MAESTRO_RUNTIME_DEV=str(checkout))
    assert origin(a)["source"] == "pin"


def test_template_examples_submit(tmp_path, monkeypatch, capsys):
    """orchestration/examples/{request.md,brief,plan}.json are what AGENTS.md tells agents to start from:
    they must pass `submit` on this runtime as they are (run_id filled in)."""
    from maestro.cli import main
    root = tmp_path / "p"
    shutil.copytree(TEMPLATE, root, ignore=shutil.ignore_patterns(".git", ".maestro"))
    cfg = root / "orchestration" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[checks.unit]\ncommand = ["python3", "-m", "unittest"]\n')
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    run(["git", "init", "-q", "-b", "main"], root)
    run(["git", "add", "-A"], root)
    run(["git", "commit", "-q", "-m", "init"], root)
    monkeypatch.chdir(root)

    def flow(*args):
        capsys.readouterr()
        code = main([str(a) for a in args])
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["ok"], out
        return out

    ex = root / "orchestration" / "examples"
    run_id = flow("new", "--topic", "example")["run_id"]
    flow("attach-request", run_id, "--file", ex / "request.md")
    for n in ("brief", "plan"):
        (tmp_path / f"{n}.json").write_text((ex / f"{n}.json").read_text().replace("REPLACE_WITH_RUN_ID", run_id))
    assert flow("submit", run_id, "--brief", tmp_path / "brief.json", "--plan", tmp_path / "plan.json")["state"] == "specified"


def test_pin_extras_install_the_optional_dependencies(tmp_path, remote, deps_dir):
    """[runtime] extras = ["slack"] installs maestro-runtime[slack] (slack_sdk) and bootstrap verifies it;
    an extra the runtime does not have is a pin error; dropping the extra keeps a working install."""
    pytest.importorskip("slack_sdk")  # its wheel is repacked from this interpreter
    d = derive(tmp_path, "app", remote, deps_dir, "v1")
    d.config('schemas = {', 'extras = ["slack"]\nschemas = {')
    d.bootstrap()
    tool = d.root / ".maestro" / "toolenv" / "bin" / "python"
    assert run([tool, "-I", "-c", "import slack_sdk"], d.root, check=False).returncode == 0
    assert "already installed" in d.bootstrap().stderr  # the extra is part of the installed pin
    d.config('extras = ["slack"]', 'extras = ["nosuch"]')
    p = d.bootstrap(check=False)
    assert p.returncode == 5 and "no extra 'nosuch'" in p.stderr, p.stderr
    assert run([tool, "-I", "-c", "import slack_sdk"], d.root, check=False).returncode == 0  # previous install kept
