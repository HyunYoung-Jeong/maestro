"""P7 risk-based review routing: review-policy.yaml (strict, frozen per plan), dual-perspective and
two-pass blind review (initial -> reveal -> reconciliation). Fake adapters, in-process workers."""

import json

import pytest

from maestro import MaestroError, packets, reviews, store

from test_p7_parallel import calls, conn_of, drive, spawned  # noqa: F401  (fixture)
from test_review_loop import FINDING, V2, implement, setup_run


def finding(fid, marker):
    return {**FINDING, "id": fid, "evidence": marker}


def verdict(ref, v="confirmed", grounds="reproduced with the same test"):
    return {"ref": ref, "verdict": v, "grounds": grounds}


BLIND = {"slot_id": "R-1", "scope_id": "T-1", "reviewer": "codex", "mode": "blind", "level": "L0",
         "required": True, "phases": ["initial", "reveal"]}
AWARE = {"slot_id": "R-2", "scope_id": "T-1", "reviewer": "codex", "mode": "context_aware", "level": "L2",
         "required": True, "phases": ["initial", "reconciliation"]}
INDEP = {"slot_id": "R-3", "scope_id": "T-1", "reviewer": "codex", "mode": "independent", "level": "L1",
         "required": True, "phases": ["initial"]}
DUAL = [BLIND, AWARE, INDEP]   # 5 calls per round: R-1 initial+reveal, R-2 initial+reconciliation, R-3 initial


def dual_run(repo, steps, slots=DUAL, budget=None):
    scenario = {"claude_lead": {"write": {"src/resume.py": V2}}}
    scenario |= {f"codex_reviewer#{i + 1}": s for i, s in enumerate(steps)}
    calls_needed = sum(len(s["phases"]) for s in slots)
    run_id, conn = setup_run(repo, scenario, slots=slots,
                             budget=budget or {"max_review_rounds": 1, "max_review_calls": calls_needed})
    implement(repo, conn, run_id)
    out = reviews.request_review(repo.root, conn, run_id)
    assert out["state"] == "reviewing", out
    return run_id, conn


def jobs_by(conn, run_id):
    return {(j["review_slot_id"], j["phase"]): j for j in reviews.round_jobs(conn, run_id, 1)}


def packet_text(conn, repo, run_id, job):
    return json.dumps(packets.load_packet(conn, repo.root, run_id, job["packet_id"])["items"])


def events(conn, run_id, type_):
    return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE run_id=? AND type=? ORDER BY seq",
                                                   (run_id, type_))]


def no_advance(monkeypatch):
    """The worker stops right after storing its result (before starting the next phase)."""
    monkeypatch.setattr(reviews, "advance", lambda *a, **kw: [])


# --- §7 "Dual-perspective, Two-pass" -------------------------------------------------------------

def test_dual_perspective_two_pass_blind(repo, spawned):
    steps = [{"findings": [finding("F-01", "CANARY-R1-INITIAL")]},                     # R-1 initial (blind)
             {"findings": [finding("F-01", "CANARY-R2-INITIAL")]},                     # R-2 initial (context)
             {"findings": []},                                                          # R-3 initial
             {"findings": [finding("F-02", "CANARY-R1-REVEAL")],                       # R-1 reveal
              "verdicts": [verdict("R-1/initial/F-01")]},
             {"findings": [], "verdicts": [verdict("R-1/initial/F-01"),                 # R-2 reconciliation
                                           verdict("R-1/reveal/F-02", "retracted", "the guard exists on line 2"),
                                           verdict("R-2/initial/F-01", "needs_evidence", "no failing test yet")]}]
    run_id, conn = dual_run(repo, steps)
    first = jobs_by(conn, run_id)
    assert set(first) == {("R-1", "initial"), ("R-2", "initial"), ("R-3", "initial")}
    assert first[("R-1", "initial")]["level"] == "L0" and first[("R-2", "initial")]["level"] == "L2"
    drive(repo, run_id)
    j = jobs_by(conn, run_id)
    assert store.get_run(conn, run_id)["state"] == "responding"

    # initial results were hash-fixed before reveal, and the records are still those bytes
    reveal_ev, recon_ev = events(conn, run_id, "review_phase_started")
    assert reveal_ev["phase"] == "reveal" and recon_ev["phase"] == "reconciliation"
    initial_ids = {j[(s, "initial")]["job_id"]: j[(s, "initial")]["result_ref"] for s in ("R-1", "R-2", "R-3")}
    assert reveal_ev["sealed"] == {jid: store.artifact_sha(conn, run_id, ref) for jid, ref in initial_ids.items()}
    for jid, ref in initial_ids.items():
        assert reviews._frozen_json(conn, repo.root, run_id, ref)["phase"] == "initial"

    # no reviewer saw another's initial output before reveal; reveal sees only its own slot
    r1i, r2i = packet_text(conn, repo, run_id, j[("R-1", "initial")]), packet_text(conn, repo, run_id, j[("R-2", "initial")])
    assert "CANARY" not in r1i and "CANARY" not in r2i
    reveal = packet_text(conn, repo, run_id, j[("R-1", "reveal")])
    assert "CANARY-R1-INITIAL" in reveal and "CANARY-R2-INITIAL" not in reveal
    recon = packet_text(conn, repo, run_id, j[("R-2", "reconciliation")])
    assert all(c in recon for c in ("CANARY-R1-INITIAL", "CANARY-R2-INITIAL", "CANARY-R1-REVEAL"))
    iso = {x["job_id"]: x for e in events(conn, run_id, "review_phase_started") for x in e["jobs"]}
    assert iso[j[("R-1", "reveal")]["job_id"]]["reviews_seen"] == {
        j[("R-1", "initial")]["job_id"]: store.artifact_sha(conn, run_id, j[("R-1", "initial")]["result_ref"])}

    # reveal/reconciliation keep the initial records and record verdicts with grounds
    rec = reviews._frozen_json(conn, repo.root, run_id, j[("R-2", "reconciliation")]["result_ref"])
    assert {v["ref"]: v["verdict"] for v in rec["verdicts"]} == {
        "R-1/initial/F-01": "confirmed", "R-1/reveal/F-02": "retracted", "R-2/initial/F-01": "needs_evidence"}
    assert set(rec["inputs"]) == {j[k]["job_id"] for k in (("R-1", "initial"), ("R-2", "initial"),
                                                           ("R-3", "initial"), ("R-1", "reveal"))}
    assert calls(conn, run_id, "codex_reviewer") == 5


def test_a_clean_dual_review_finishes_and_a_missing_phase_blocks_done(repo, spawned):
    run_id, conn = dual_run(repo, [{}, {}, {}, {"verdicts": []}, {"verdicts": []}])
    drive(repo, run_id)
    j = jobs_by(conn, run_id)
    assert len(j) == 5 and store.get_run(conn, run_id)["state"] == "responding"
    conn.execute("DELETE FROM review_jobs WHERE job_id=?", (j[("R-2", "reconciliation")]["job_id"],))  # lost
    for k in (("R-1", "initial"), ("R-2", "initial"), ("R-3", "initial"), ("R-1", "reveal")):
        with pytest.raises(MaestroError) as e:  # a later phase that could judge them is missing: not final
            reviews.respond(repo.root, conn, run_id, {"job_id": j[k]["job_id"], "scope_id": "T-1",
                                                      "candidate_id": j[k]["candidate_id"], "responses": []})
        assert e.value.code == "results_not_ready"
    assert store.get_run(conn, run_id)["state"] == "responding"              # required phase missing: never done


def test_every_phase_response_is_needed_for_done(repo, spawned):
    run_id, conn = dual_run(repo, [{}, {}, {}, {"verdicts": []}, {"verdicts": []}])
    drive(repo, run_id)
    states = [reviews.respond(repo.root, conn, run_id, {"job_id": x["job_id"], "scope_id": "T-1",
                                                        "candidate_id": x["candidate_id"], "responses": []})["state"]
              for x in jobs_by(conn, run_id).values()]
    assert states == ["responding"] * 4 + ["done"]


def test_reveal_needs_every_initial_result(repo, spawned, monkeypatch):
    run_id, conn = dual_run(repo, [{}, {}, {}])
    no_advance(monkeypatch)
    reviews.run_job(repo.root, conn_of(repo), run_id, jobs_by(conn, run_id)[("R-1", "initial")]["job_id"])
    with pytest.raises(MaestroError) as e:
        reviews.schedule_phase(repo.root, conn, run_id, 1, 1, "reveal")
    assert e.value.code == "initial_missing" and set(e.value.details["missing"]) == {"R-2/initial", "R-3/initial"}
    assert ("R-1", "reveal") not in jobs_by(conn, run_id)


def test_a_later_phase_cannot_edit_an_initial_record(repo, spawned):
    edited = {**finding("F-01", "rewritten by the reveal"), "severity": "minor"}
    run_id, conn = dual_run(repo, [{"findings": [finding("F-01", "original")]}, {}, {},
                                   {"findings": [edited], "verdicts": [verdict("R-1/initial/F-01")]}])
    drive(repo, run_id)
    j = jobs_by(conn, run_id)
    rv = j[("R-1", "reveal")]
    assert (rv["state"], rv["failure"]) == ("failed", "schema_violation") and "immutable" in rv["failure_detail"]
    initial = reviews._frozen_json(conn, repo.root, run_id, j[("R-1", "initial")]["result_ref"])
    assert initial["findings"][0]["evidence"] == "original"


def test_a_tampered_initial_record_is_never_revealed(repo, spawned, monkeypatch):
    run_id, conn = dual_run(repo, [{"findings": [finding("F-01", "original")]}, {}, {}])
    no_advance(monkeypatch)
    drive(repo, run_id)
    monkeypatch.undo()
    path = repo.root / ".maestro" / "runs" / run_id / jobs_by(conn, run_id)[("R-1", "initial")]["result_ref"]
    path.write_text(path.read_text().replace("original", "tampered"))
    with pytest.raises(MaestroError) as e:
        reviews.advance(repo.root, conn, run_id, 1, 1)
    assert e.value.code == "artifact_missing" and ("R-1", "reveal") not in jobs_by(conn, run_id)


def test_every_earlier_finding_needs_one_verdict(repo, spawned):
    run_id, conn = dual_run(repo, [{"findings": [finding("F-01", "x")]}, {}, {}, {"verdicts": []}])
    drive(repo, run_id)
    rv = jobs_by(conn, run_id)[("R-1", "reveal")]
    assert rv["state"] == "failed" and "needs a verdict" in rv["failure_detail"]
    assert store.get_run(conn, run_id)["state"] == "reviewing"               # never responding, never done


def test_each_phase_starts_once_even_when_two_workers_race(repo, spawned, monkeypatch):
    run_id, conn = dual_run(repo, [{}, {}, {}, {"verdicts": []}, {"verdicts": []}])
    real = reviews.advance
    no_advance(monkeypatch)
    drive(repo, run_id)                                                       # initials done, no reveal yet
    monkeypatch.setattr(reviews, "advance", real)
    other, first, orig = conn_of(repo), [], reviews._discard

    def hooked(*a, **kw):  # worker B runs the same phase start in A's gap before its write transaction
        orig(*a, **kw)
        if not first:
            first.append(None)
            first[0] = reviews.schedule_phase(repo.root, other, run_id, 1, 1, "reveal")

    monkeypatch.setattr(reviews, "_discard", hooked)
    mine = reviews.advance(repo.root, conn, run_id, 1, 1)
    assert len(first[0]) == 1 and mine == []
    assert len([e for e in events(conn, run_id, "review_phase_started") if e["phase"] == "reveal"]) == 1


def test_a_worker_lost_between_phases_is_resumed_once(repo, spawned, monkeypatch):
    run_id, conn = dual_run(repo, [{}, {}, {}, {"failure": "timeout"}, {"verdicts": []}, {"verdicts": []}])
    real = reviews.advance
    no_advance(monkeypatch)
    drive(repo, run_id)
    assert reviews.next_command(conn, run_id) == f"./dev/flow resume {run_id}"
    monkeypatch.setattr(reviews, "advance", real)
    reviews.resume(repo.root, conn, run_id)
    reviews.resume(repo.root, conn, run_id)                                   # a second resume starts nothing new
    assert [k for k in jobs_by(conn, run_id) if k[1] == "reveal"] == [("R-1", "reveal")]
    drive(repo, run_id)                                                       # the reveal call times out
    assert reviews.next_command(conn, run_id) == f"./dev/flow resume {run_id} --restart"
    reviews.resume(repo.root, conn, run_id, restart=True)
    drive(repo, run_id)
    j = jobs_by(conn, run_id)
    assert j[("R-1", "reveal")]["attempts"] == 2 and store.get_run(conn, run_id)["state"] == "responding"
    assert [e["phase"] for e in events(conn, run_id, "review_phase_started")] == ["reveal", "reconciliation"]


def test_the_round_budget_counts_every_phase(repo, spawned):  # F-20: refused at submit, before any lead call
    run_id = repo.flow("new", "--topic", "budget")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, review_slots=DUAL,
                          budget={"max_review_rounds": 1, "max_review_calls": 4})
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p.json", plan))
    assert not out["ok"] and "every phase of every required review slot" in out["error"]["message"], out
    assert not spawned


# --- review-policy.yaml ----------------------------------------------------------------------------

def submit(repo, slots, policy=None):
    if policy is not None:
        repo.write("orchestration/review-policy.yaml", policy)
    run_id = repo.flow("new", "--topic", "policy")["run_id"]
    repo.flow("attach-request", run_id, "--file", "-", stdin=b"x\n")
    plan = repo.json_file("plan-v3-claude-lead.json", run_id=run_id, review_slots=slots,
                          budget={"max_review_rounds": 1, "max_review_calls": 9})
    out = repo.flow("submit", run_id, "--brief", repo.save("b.json", repo.json_file("brief-v2.json", run_id=run_id)),
                    "--plan", repo.save("p.json", plan))
    return run_id, out


SECURITY = """schema_version: 1
default_class: routine
classes:
  routine:
    min_slots: [{mode: independent, phases: [initial]}]
    isolation: materialized_packet
    reveal: after_all_initial
  security:
    min_slots:
      - {mode: independent, phases: [initial]}
      - {mode: adversarial, phases: [initial]}
    isolation: materialized_packet
    reveal: after_all_initial
rules:
  - {paths: [src/auth/], class: security}
  - {paths: [src/], class: security}
"""
ADVERSARIAL = {**INDEP, "slot_id": "R-4", "mode": "adversarial", "level": "L1"}


def test_the_policy_minimum_is_enforced_and_frozen(repo):
    _, out = submit(repo, [INDEP], SECURITY)
    assert out["error"]["code"] == "invalid_plan" and "weaken" in out["error"]["message"]
    assert out["error"]["risk_class"] == "security"
    run_id, out = submit(repo, [INDEP, ADVERSARIAL], SECURITY)
    assert out["ok"], out
    rd = repo.root / ".maestro" / "runs" / run_id
    frozen = json.loads((rd / "review-policy-v1.json").read_text())
    assert frozen["task_classes"] == {"T-1": ["routine", "security"]} and frozen["source"].endswith("review-policy.yaml")
    from maestro.artifacts import canonical_json, sha256
    assert frozen["policy_hash"] == sha256(canonical_json(frozen["policy"]))
    assert frozen["source_sha256"] == sha256((repo.root / "orchestration" / "review-policy.yaml").read_bytes())
    conn = store.connect(repo.root / ".maestro")
    ev = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE run_id=? AND type='spec_confirmed'",
                                                 (run_id,))][0]
    assert ev["review_policy"]["policy_hash"] == frozen["policy_hash"]
    assert ev["artifacts"]["review-policy-v1.json"] == store.artifact_sha(conn, run_id, "review-policy-v1.json")
    repo.write("orchestration/review-policy.yaml", SECURITY.replace("default_class: routine", "default_class: security"))
    assert json.loads((rd / "review-policy-v1.json").read_text()) == frozen   # later edits never reach this run


def test_without_a_policy_file_the_counterpart_independent_review_is_required(repo):
    _, out = submit(repo, [{**BLIND, "phases": ["initial"]}])
    assert out["error"]["code"] == "invalid_plan" and "independent" in out["error"]["message"]
    run_id, out = submit(repo, [INDEP])
    assert out["ok"]
    frozen = json.loads((repo.root / ".maestro" / "runs" / run_id / "review-policy-v1.json").read_text())
    assert frozen["source"] == "builtin-default" and frozen["source_sha256"] is None


@pytest.mark.parametrize("policy, message", [
    (SECURITY.replace("schema_version: 1", "schema_version: 1.0"), "schema_version"),
    (SECURITY.replace("rules:", "colour: blue\nrules:"), "unknown keys ['colour']"),
    (SECURITY.replace("isolation: materialized_packet\n    reveal", "isolation: none\n    reveal", 1), "isolation"),
    (SECURITY.replace("reveal: after_all_initial\n  security", "reveal: always\n  security"), "reveal"),
    (SECURITY.replace("{mode: adversarial", "{mode: telepathic"), "mode"),
    (SECURITY.replace("{mode: adversarial, phases: [initial]}", "{mode: adversarial, phases: [reveal]}"), "initial"),
    (SECURITY.replace("class: security}\n  - {paths: [src/]", "class: secure}\n  - {paths: [src/]"), "not a class"),
    (SECURITY.replace("paths: [src/auth/]", "paths: src/auth/"), "list"),
    (SECURITY.replace("min_slots: [{mode: independent, phases: [initial]}]", "min_slots: []"), "non-empty"),
    ("- not a mapping\n", "mapping"),
    ("classes: {", "YAML"),
])
def test_the_policy_is_validated_strictly(repo, policy, message):
    _, out = submit(repo, [INDEP, ADVERSARIAL], policy)
    assert out["error"]["code"] == "invalid_review_policy" and message in out["error"]["message"]


@pytest.mark.parametrize("slot, message", [
    ({**INDEP, "level": "L0"}, "runs at ['L1']"),
    ({**AWARE, "level": "L1"}, "runs at ['L2', 'L3']"),
    ({**BLIND, "phases": ["reveal", "initial"]}, "start with 'initial'"),
    ({**BLIND, "phases": ["initial", "reconciliation", "reveal"]}, "keep the order"),
])
def test_slot_levels_and_phase_order_are_validated(repo, slot, message):
    _, out = submit(repo, [INDEP if slot["slot_id"] != "R-3" else {**INDEP, "slot_id": "R-9"}, slot])
    assert out["error"]["code"] == "invalid_plan" and message in out["error"]["message"]


def test_detached_workers_run_every_phase(repo):
    """Real detached workers (no in-process shortcut): the worker that stores the last initial result
    starts the reveal worker itself."""
    import time
    slots = [{**BLIND}, INDEP]
    # the two initial workers race for codex_reviewer#1/#2, so both steps are the same
    run_id, conn = dual_run(repo, [{"findings": [finding("F-01", "x")]}, {"findings": [finding("F-01", "x")]},
                                   {"verdicts": [verdict("R-1/initial/F-01")]}], slots=slots)
    deadline = time.monotonic() + 60
    while store.get_run(conn, run_id)["state"] == "reviewing" and time.monotonic() < deadline:
        reviews.reconcile(conn, run_id)
        time.sleep(0.1)
    assert store.get_run(conn, run_id)["state"] == "responding"
    assert {(j["review_slot_id"], j["phase"], j["state"]) for j in reviews.round_jobs(conn, run_id, 1)} == {
        ("R-1", "initial", "done"), ("R-3", "initial", "done"), ("R-1", "reveal", "done")}


def test_a_finding_retracted_by_a_later_phase_needs_no_answer_and_no_fix(repo, spawned):
    steps = [{"findings": [finding("F-01", "A")]}, {"findings": [finding("F-01", "B")]}, {"findings": []},
             {"findings": [finding("F-02", "C")], "verdicts": [verdict("R-1/initial/F-01", "retracted", "not a bug")]},
             {"findings": [], "verdicts": [verdict("R-1/initial/F-01", "retracted", "agreed"),
                                           verdict("R-1/reveal/F-02", "retracted", "the guard exists"),
                                           verdict("R-2/initial/F-01", "needs_evidence", "no failing test yet")]}]
    run_id, conn = dual_run(repo, steps)
    drive(repo, run_id)
    j = jobs_by(conn, run_id)
    open_ = {k: [f["id"] for f in reviews._open_findings(conn, repo.root, v)] for k, v in j.items()}
    assert open_ == {("R-1", "initial"): [], ("R-1", "reveal"): [], ("R-2", "initial"): ["F-01"],
                     ("R-2", "reconciliation"): [], ("R-3", "initial"): []}
    run = store.get_run(conn, run_id)
    assert [f["evidence"] for f in reviews._previous_findings(conn, repo.root, run, "T-1")] == ["B"]
    # a retracted finding needs no answer; the confirmed-pending one still does
    r1 = j[("R-1", "initial")]
    reviews.respond(repo.root, conn, run_id, {"job_id": r1["job_id"], "scope_id": "T-1",
                                              "candidate_id": r1["candidate_id"], "responses": []})
    r2 = j[("R-2", "initial")]
    with pytest.raises(MaestroError) as e:
        reviews.respond(repo.root, conn, run_id, {"job_id": r2["job_id"], "scope_id": "T-1",
                                                  "candidate_id": r2["candidate_id"], "responses": []})
    assert e.value.code == "missing_responses"


def test_answers_wait_until_the_rounds_verdicts_are_final(repo, spawned, monkeypatch):
    steps = [{"findings": [finding("F-01", "A")]}, {"findings": []}, {"findings": []},
             {"findings": [], "verdicts": [verdict("R-1/initial/F-01", "retracted", "not a bug")]},
             {"findings": [], "verdicts": [verdict("R-1/initial/F-01", "confirmed", "it is a bug")]}]
    run_id, conn = dual_run(repo, steps)
    no_advance(monkeypatch)  # initial results stored; reveal and reconciliation not started
    drive(repo, run_id)
    assert store.get_run(conn, run_id)["state"] == "reviewing"
    r1 = jobs_by(conn, run_id)[("R-1", "initial")]
    assert r1["state"] == "done"
    with pytest.raises(MaestroError) as e:  # an empty answer now would miss a finding reopened later
        reviews.respond(repo.root, conn, run_id, {"job_id": r1["job_id"], "scope_id": "T-1",
                                                  "candidate_id": r1["candidate_id"], "responses": []})
    assert e.value.code == "results_not_ready"
