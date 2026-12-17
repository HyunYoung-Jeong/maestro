"""agy sign-in handling: a lapsed sign-in fails fast as `auth_required` instead of waiting 60 s for a
login (observed 2026-12-17), and `doctor --auth` reports sign-in and quota via `agy usage`."""
import json
import os
import time

from maestro import doctor
from maestro.adapters import Budget, FINDINGS_SCHEMA, antigravity

from test_adapters import CFG, stub  # noqa: F401  (fixture)

PROMPT = ("Authentication required. Please visit the URL to log in:\n  https://accounts.example/o/oauth2/auth\n\n"
          "Waiting for authentication (timeout 60s)...\n")


def test_a_login_prompt_fails_fast_as_auth_required(stub):
    stub.play("", rc=1, stderr=PROMPT, stderr_first=True, sleep=30)
    t = time.monotonic()
    res = antigravity.review(stub.packet, FINDINGS_SCHEMA, CFG["agy"], Budget(60), prompt="P", out_dir=stub.out,
                             job_id="J-1")
    assert time.monotonic() - t < 10                         # not the 30 s the CLI would wait
    assert res.failure == "auth_required" and "agy login" in res.failure_detail


def test_an_auth_failure_after_the_wait_is_auth_required_too(stub):
    stub.play(json.dumps({"status": "ERROR", "error": "authentication failed or timed out"}), rc=1,
              stderr="Error: authentication timed out.\nerror: authentication failed or timed out\n")
    res = antigravity.review(stub.packet, FINDINGS_SCHEMA, CFG["agy"], Budget(60), prompt="P", out_dir=stub.out,
                             job_id="J-1")
    assert res.failure == "auth_required"


def test_other_failures_are_unchanged(stub):
    stub.play("", rc=1, stderr="error: invalid model selection\n")
    res = antigravity.review(stub.packet, FINDINGS_SCHEMA, CFG["agy"], Budget(60), prompt="P", out_dir=stub.out,
                             job_id="J-1")
    assert res.failure == "nonzero_exit"


def fake_agy(tmp_path, monkeypatch, body):
    exe = tmp_path / "bin" / "agy"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")


def test_doctor_auth_reads_quota_rows(tmp_path, monkeypatch):
    fake_agy(tmp_path, monkeypatch, 'printf "Gemini Models\\tWeekly Limit Remaining\\t94%%\\t2026-12-23T06:41:28Z\\n"\n')
    out = doctor.agy_auth()
    assert out["signed_in"] is True and out["quota"][0]["remaining"] == "94%"


def test_doctor_auth_reports_a_lapsed_sign_in(tmp_path, monkeypatch):
    fake_agy(tmp_path, monkeypatch, 'echo "Authentication required. Please visit the URL to log in:"\nexit 1\n')
    out = doctor.agy_auth()
    assert out["signed_in"] is False and "agy login" in out["error"]
