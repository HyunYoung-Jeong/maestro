"""OS reviewer isolation (ADR-0008): profile text, adapter wiring (stub CLIs, a stand-in for
sandbox-exec), and the real seatbelt with /bin/cat and /bin/sh only. No CLI or model is called."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from maestro import MaestroError, reviews, sandbox
from maestro.adapters import antigravity

from test_adapters import CFG, FINDING, claude_out, codex_out, stub  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def stand_in_home(tmp_path_factory, monkeypatch):
    """Profiles list home-relative paths: every test gets its own empty home, not the developer's."""
    home = tmp_path_factory.mktemp("home")
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("{}\n")  # a signed-in Codex, as far as the adapters check
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return home


@pytest.fixture
def packets():
    """An own packet dir and a sibling, where the runtime makes them (the temp dir)."""
    own = Path(tempfile.mkdtemp(prefix=f"{sandbox.PACKET_PREFIX}r-test-j-own-"))
    sib = Path(tempfile.mkdtemp(prefix=f"{sandbox.PACKET_PREFIX}r-test-j-sib-"))
    (own / "task.md").write_text("OWN-PACKET\n")
    (sib / "findings.json").write_text("CANARY-SIBLING\n")
    yield own, sib
    shutil.rmtree(own, ignore_errors=True)
    shutil.rmtree(sib, ignore_errors=True)


# --- profile text -------------------------------------------------------------------------------

def test_profile_denies_project_run_dir_and_packets_but_reads_its_own(tmp_path, packets):
    own, _ = packets
    proj = tmp_path / "proj"
    text = sandbox.profile(sandbox.Spec(deny=(str(proj), str(proj / ".maestro" / "runs" / "r")), packet=str(own)))
    lines = text.splitlines()
    real_proj, real_own = os.path.realpath(proj), os.path.realpath(own)
    assert real_proj.startswith("/private/") or not str(proj).startswith("/var/")     # /var -> /private/var
    assert lines[:2] == ["(version 1)", "(allow default)"]
    assert f'(deny file-read* file-write* (subpath "{real_proj}"))' in lines
    assert f'(deny file-read* file-write* (subpath "{real_proj}/.maestro/runs/r"))' in lines
    packet_rule = next(line for line in lines if "regex" in line)
    assert packet_rule == f'(deny file-read* file-write* (regex #"/{sandbox.PACKET_PREFIX}"))'
    assert lines.index(packet_rule) < len(lines) - 1                                  # before the own-packet allow
    assert lines[-1] == f'(allow file-read* (subpath "{real_own}"))'                 # later rules win
    assert "(deny file-write*)" not in lines                                          # claude: writes default


def test_codex_profile_denies_every_write_but_its_home(tmp_path, packets):
    own, _ = packets
    text = sandbox.profile(sandbox.Spec(deny=(str(tmp_path / "p"),), packet=str(own)), write_only=[tmp_path / "home"])
    assert "(deny file-write*)" in text
    assert (f'(allow file-write* (subpath "{os.path.realpath(tmp_path / "home")}") (literal "/dev/null") '
            '(literal "/dev/tty") (regex #"^/dev/fd/"))') in text


def test_packet_dir_regex_matches_the_prefix_as_a_path_component_anywhere():
    text = sandbox.profile(sandbox.Spec(deny=(), packet="/tmp/a.b+c/maestro-packet-x"))
    assert '(regex #"/maestro-packet-")' in text


@pytest.mark.parametrize("bad", ['/tmp/a"b', "/tmp/a\\b", "/tmp/a\nb"])
def test_paths_that_are_not_safe_sbpl_literals_are_refused(bad):
    with pytest.raises(sandbox.Unavailable):
        sandbox.profile(sandbox.Spec(deny=(bad,), packet="/tmp/maestro-packet-x"))


# --- adapter wiring (stub CLIs; a stand-in for sandbox-exec that drops `-f <profile>`) ------------

@pytest.fixture
def shim(tmp_path, monkeypatch):
    exe = tmp_path / "sandbox-exec-shim"
    exe.write_text('#!/bin/sh\n[ "$1" = "-f" ] && [ -f "$2" ] || exit 97\nshift 2\nexec "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setattr(sandbox, "SANDBOX_EXEC", str(exe))
    monkeypatch.setattr(sandbox, "problem", lambda: None)
    return str(exe)


def spec_for(stub):
    return sandbox.Spec(deny=(str(stub.tmp / "proj"),), packet=str(stub.packet))


def test_claude_reviewer_runs_under_the_wrapper(stub, shim):
    stub.play(claude_out({"findings": [FINDING]}))
    res = claude_review(stub, spec_for(stub))
    assert res.ok and res.argv[:2] == [shim, "-f"] and res.argv[3].endswith("/claude")
    assert res.extra["sandbox"] == "outer_seatbelt"
    prof = Path(res.argv[2])
    assert prof.name == sandbox.PROFILE_FILE and prof.parent.name == res.attempt_id
    assert os.path.realpath(stub.packet) in prof.read_text()
    assert stub.record["argv"][0] == "-p"                                  # the CLI's own argv is unchanged


def claude_review(stub, spec):
    from maestro.adapters import Budget, FINDINGS_SCHEMA, claude
    return claude.review(stub.packet, FINDINGS_SCHEMA, CFG["claude"], Budget(30, 0.5), prompt="P",
                         out_dir=stub.out, job_id="J-1", sandbox=spec)


def codex_review(stub, spec):
    from maestro.adapters import Budget, FINDINGS_SCHEMA, codex
    return codex.review(stub.packet, FINDINGS_SCHEMA, CFG["codex"], Budget(30), prompt="P",
                        out_dir=stub.out, job_id="J-1", sandbox=spec)


def test_codex_swaps_its_own_sandbox_only_under_the_wrapper(stub, shim):
    stub.play(codex_out('{"findings": []}'))
    res = codex_review(stub, spec_for(stub))
    argv = stub.record["argv"]
    assert res.ok and res.argv[0] == shim and res.extra["sandbox"] == "outer_seatbelt"
    assert argv[argv.index("-s") + 1] == "danger-full-access"
    home = stub.record["env"]["CODEX_HOME"]
    assert f'(allow file-write* (subpath "{os.path.realpath(home)}")' in Path(res.argv[2]).read_text()
    res = codex_review(stub, None)                                          # no wrapper: its own read-only sandbox
    argv = stub.record["argv"]
    assert res.ok and res.argv[0] != shim and "sandbox" not in res.extra
    assert argv[argv.index("-s") + 1] == "read-only"


@pytest.mark.parametrize("which", ["claude", "codex", "agy"])
def test_no_sandbox_exec_refuses_the_reviewer_call(stub, monkeypatch, which):
    monkeypatch.setattr(sandbox, "SANDBOX_EXEC", str(stub.tmp / "missing-sandbox-exec"))
    from maestro.adapters import Budget, FINDINGS_SCHEMA, claude, codex
    mod = {"claude": claude, "codex": codex, "agy": antigravity}[which]
    res = mod.review(stub.packet, FINDINGS_SCHEMA, CFG[which], Budget(30, 0.5), prompt="P", out_dir=stub.out,
                     job_id="J-1", sandbox=spec_for(stub))
    assert res.failure == "isolation_unavailable" and not stub.record_path.exists()   # nothing ran


def test_isolation_config_default_explicit_and_invalid(repo):
    assert reviews.review_isolation(repo.root) == "os"
    repo.write("orchestration/config.toml", '[review]\nisolation = "packet_only"\n')
    assert reviews.review_isolation(repo.root) == "packet_only"
    repo.write("orchestration/config.toml", '[review]\nisolation = "none"\n')
    with pytest.raises(MaestroError) as e:
        reviews.review_isolation(repo.root)
    assert e.value.code == "invalid_config"


# --- the real seatbelt: local only, no CLI, no model ------------------------------------------------

seatbelt = pytest.mark.skipif(sandbox.problem() is not None, reason=str(sandbox.problem()))


def run(wrap, *argv, **kw):
    return subprocess.run([*wrap, *argv], capture_output=True, text=True, **kw)


@seatbelt
def test_real_seatbelt_denies_siblings_and_the_project_but_not_its_own_packet(tmp_path, packets):
    own, sib = packets
    proj = tmp_path / "proj"
    (proj / ".maestro").mkdir(parents=True)
    (proj / "secret.txt").write_text("CANARY-PROJECT\n")
    wrap = sandbox.wrapper(sandbox.Spec(deny=(str(proj),), packet=str(own)), tmp_path / "attempt")
    assert run(wrap, "/bin/cat", str(own / "task.md")).stdout == "OWN-PACKET\n"
    for denied in (sib / "findings.json", proj / "secret.txt"):
        out = run(wrap, "/bin/cat", str(denied))
        assert out.returncode != 0 and "CANARY" not in out.stdout and "Operation not permitted" in out.stderr
    # the attempt's stdout file (opened by the runtime; in the real layout inside the denied run dir) works,
    # any other file there does not, even as an inherited fd (`cat` checks its stdout)
    attempt = proj / ".maestro" / "attempt"
    wrap = sandbox.wrapper(sandbox.Spec(deny=(str(proj),), packet=str(own)), attempt)
    with open(attempt / "stdout", "w") as so:
        assert subprocess.run([*wrap, "/bin/cat", str(own / "task.md")], stdout=so).returncode == 0
    assert (attempt / "stdout").read_text() == "OWN-PACKET\n"
    with open(attempt / "other", "w") as so:
        assert subprocess.run([*wrap, "/bin/cat", str(own / "task.md")], stdout=so, stderr=subprocess.DEVNULL
                              ).returncode != 0


@seatbelt
def test_real_seatbelt_codex_profile_denies_writes_outside_its_home(tmp_path, packets):
    own, _ = packets
    home = tmp_path / "codexhome"
    home.mkdir()
    wrap = sandbox.wrapper(sandbox.Spec(deny=(str(tmp_path / "proj"),), packet=str(own)), tmp_path / "attempt",
                           write_only=[home])
    assert run(wrap, "/bin/sh", "-c", f"echo x > {home}/ok").returncode == 0 and (home / "ok").exists()
    for target in (tmp_path / "outside", own / "written"):
        assert run(wrap, "/bin/sh", "-c", f"echo x > {target}").returncode != 0 and not target.exists()
    assert run(wrap, "/bin/cat", str(own / "task.md")).stdout == "OWN-PACKET\n"


@seatbelt
def test_doctor_runs_only_true_under_a_trivial_profile():
    assert sandbox.doctor() == {"available": True, "path": sandbox.SANDBOX_EXEC}


def denied(out) -> bool:
    return out.returncode != 0 and "CANARY" not in out.stdout and "Operation not permitted" in out.stderr


@seatbelt
def test_real_seatbelt_denies_credential_dirs_and_the_other_providers_settings(tmp_path, packets, monkeypatch):
    """A stand-in home: ~/.ssh and ~/.aws are denied to every reviewer; a Codex reviewer reads only
    auth.json in ~/.codex and none of ~/.claude; a Claude reviewer none of ~/.codex (F-01/F-04)."""
    own, _ = packets
    home = tmp_path / "home"
    for rel, text in ((".ssh/id_test", "CANARY-SSH"), (".aws/credentials", "CANARY-AWS"),
                      (".codex/auth.json", "AUTH"), (".codex/config.toml", "CANARY-CODEX-CONFIG"),
                      (".claude/settings.json", "CANARY-CLAUDE")):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text + "\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    base = sandbox.Spec(deny=(str(tmp_path / "proj"),), packet=str(own))
    spec, readable, _ = sandbox.for_adapter(base, "codex")
    codexhome = tmp_path / "codexhome"
    codexhome.mkdir()
    (codexhome / "auth.json").symlink_to(home / ".codex/auth.json")  # the production layout (codex._isolated_home)
    wrap = sandbox.wrapper(spec, tmp_path / "a-codex", write_only=[codexhome], read_files=readable)
    assert run(wrap, "/bin/cat", str(codexhome / "auth.json")).stdout == "AUTH\n"
    for path in (".ssh/id_test", ".aws/credentials", ".codex/config.toml", ".claude/settings.json"):
        assert denied(run(wrap, "/bin/cat", str(home / path))), path
    assert denied(run(wrap, "/usr/bin/touch", str(home / ".codex/AGENTS.md")))
    assert not (home / ".codex/AGENTS.md").exists()
    (home / ".azure").mkdir()  # a credential folder made after the profile was written is denied too
    (home / ".azure/token").write_text("CANARY-AZ\n")
    assert denied(run(wrap, "/bin/cat", str(home / ".azure/token")))
    spec, readable, _ = sandbox.for_adapter(base, "claude")
    wrap = sandbox.wrapper(spec, tmp_path / "a-claude", read_files=readable)
    assert run(wrap, "/bin/cat", str(home / ".claude/settings.json")).stdout == "CANARY-CLAUDE\n"  # its own settings
    for path in (".ssh/id_test", ".codex/auth.json"):
        assert denied(run(wrap, "/bin/cat", str(home / path))), path


@seatbelt
def test_real_seatbelt_interactive_codex_keeps_its_home_but_cannot_steer_later_sessions(tmp_path, packets,
                                                                                        stand_in_home):
    own, _ = packets
    home = stand_in_home
    for rel in (".ssh/id_test", ".codex/config.toml", ".codex/sessions/s1.jsonl", ".claude/settings.json"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("CANARY\n")
    spec, readable, steering = sandbox.for_adapter(sandbox.Spec(deny=(str(tmp_path / "proj"),), packet=str(own)),
                                                   "codex", interactive=True)
    wrap = sandbox.wrapper(spec, tmp_path / "a", write_only=[home / ".codex"], read_files=readable, no_write=steering)
    assert run(wrap, "/bin/sh", "-c", f"echo x >> {home}/.codex/sessions/s1.jsonl").returncode == 0  # its own state
    assert run(wrap, "/bin/cat", str(home / ".codex/config.toml")).stdout == "CANARY\n"           # its settings
    for d in (".codex/rules", ".codex/skills/s", ".codex/memories"):  # the dirs exist: only the write is tested
        (home / d).mkdir(parents=True)
    for target in (".codex/AGENTS.md", ".codex/config.toml", ".codex/rules/x.rules", ".codex/skills/s/SKILL.md",
                   ".codex/memories/m.md", ".codex/memories_1.sqlite-wal"):
        before = (home / target).read_text() if (home / target).exists() else None
        assert denied(run(wrap, "/usr/bin/touch", str(home / target))), target
        assert ((home / target).read_text() if (home / target).exists() else None) == before, target
    for path in (".ssh/id_test", ".claude/settings.json"):
        assert denied(run(wrap, "/bin/cat", str(home / path))), path


@seatbelt
def test_real_seatbelt_resists_links_renames_and_case_tricks(tmp_path, packets, stand_in_home):
    own, _ = packets
    home = stand_in_home
    elsewhere = tmp_path / "elsewhere-ssh"
    elsewhere.mkdir()
    (elsewhere / "id").write_text("CANARY-SSH\n")
    (home / ".ssh").symlink_to(elsewhere)  # a credential folder that is a link
    (home / ".codex/sessions").mkdir()
    (home / ".codex/config.toml").write_text("ORIGINAL\n")
    spec, readable, steering = sandbox.for_adapter(sandbox.Spec(deny=(str(tmp_path / "proj"),), packet=str(own)),
                                                   "codex", interactive=True)
    wrap = sandbox.wrapper(spec, tmp_path / "a", write_only=[home / ".codex"], read_files=readable, no_write=steering)
    c = home / ".codex"
    for path in (home / ".ssh/id", elsewhere / "id", home / ".SSH/id"):
        assert denied(run(wrap, "/bin/cat", str(path))), path
    assert run(wrap, "/bin/sh", "-c", f"echo s > {c}/sessions/n").returncode == 0  # the setup itself is allowed
    for attack in (f"echo P > {c}/CONFIG.TOML",                                    # another case of a protected name
                   f"ln {c}/config.toml {c}/sessions/h && echo P >> {c}/sessions/h",  # a hard link, then write it
                   f"mv {c}/sessions/n {c}/config.toml",                            # a rename onto it
                   f"ln -s {c}/sessions/n {c}/AGENTS.md",                           # a symlink at a protected name
                   f"mkdir {c}/sessions/rules && mv {c}/sessions/rules {c}/rules"):   # a dir renamed into place
        assert run(wrap, "/bin/sh", "-c", attack).returncode != 0, attack
    assert (c / "config.toml").read_text() == "ORIGINAL\n"
    assert not (c / "AGENTS.md").is_symlink() and not (c / "rules").exists()
