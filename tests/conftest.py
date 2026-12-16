import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from maestro.cli import main

FIXTURES = Path(__file__).parent / "fixtures"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "test")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "test@example.invalid")


class Repo:
    def __init__(self, root: Path, capsys, monkeypatch):
        self.root, self._capsys, self._mp = root, capsys, monkeypatch

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, *paths, msg="c"):
        git(self.root, "add", "--", *paths)
        git(self.root, "commit", "-q", "-m", msg)

    def flow(self, *args, stdin: bytes | None = None):
        if stdin is not None:
            import io, sys
            self._mp.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
        self._capsys.readouterr()
        code = main([str(a) for a in args])
        out = json.loads(self._capsys.readouterr().out)
        assert (code == 0) == out["ok"], out
        return out

    def json_file(self, name, **changes):
        doc = json.loads((FIXTURES / name).read_text("utf-8"))
        doc.update(changes)
        return doc

    def save(self, name, doc):
        path = self.root.parent / name
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return path


@pytest.fixture
def repo(tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "orchestration").mkdir()
    shutil.copy(FIXTURES / "models.yaml", root / "orchestration" / "models.yaml")
    shutil.copy(FIXTURES / "config.toml", root / "orchestration" / "config.toml")
    (root / ".gitignore").write_text(".maestro/\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    monkeypatch.chdir(root)
    return Repo(root, capsys, monkeypatch)


@pytest.fixture
def bounded_watch(monkeypatch):
    """`watch` follows a run until a terminal state; fail with a clear error instead of spinning."""
    import time
    real, deadline = time.sleep, time.monotonic() + 30

    def sleep(seconds):
        if time.monotonic() > deadline:
            raise AssertionError("watch did not reach a terminal state within 30 s")
        real(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
