import json

from maestro import context_routing, packets

from fixtures.p4_ctx.helpers import BLIND_SLOT, make_candidate, make_run

CFG = {"token_budget": 50000, "canaries": []}


def req(snap, **kw):
    base = {"requester_role": "reviewer", "job_id": "job-1", "task_id": "T-1", "purpose": "need more context",
            "level": "L0", "snapshot_id": snap["snapshot"]["snapshot_id"], "slot_id": "R-1", "phase": "initial"}
    return {**base, **kw}


def handle(repo, conn, run_id, r, **kw):
    return context_routing.handle(conn, repo.root, run_id, r, destination="codex", config=CFG, **kw)


def test_blind_phase_cannot_widen_and_new_packet_is_new(repo, tmp_path):
    independent = {**BLIND_SLOT, "slot_id": "R-2", "mode": "independent", "level": "L1", "phases": ["initial"]}
    run_id, conn, snap = make_run(repo, plan_changes={"review_slots": [BLIND_SLOT, independent],  # P7 policy
                                                      "budget": {"max_review_rounds": 1, "max_review_calls": 3}})
    cand = make_candidate(tmp_path)
    first = packets.build_packet(conn, repo.root, run_id, task_id="T-1", role="reviewer:R-1:initial",
                                 level="L0", destination="codex", candidate=cand, config=CFG)
    first_path = repo.root / ".maestro" / "runs" / run_id / "packets" / f"{first['packet_id']}.json"
    first_bytes = first_path.read_bytes()

    wide = handle(repo, conn, run_id, req(snap, level="L1"), candidate=cand)
    assert wide["status"] == "rejected" and wide["code"] == "blind_phase_widening" and wide["packet"] is None

    ok = handle(repo, conn, run_id, req(snap, purpose="the diff references a helper"), candidate=cand)
    assert ok["status"] == "accepted" and ok["packet"]["status"] == "ready"
    assert ok["packet"]["packet_id"] != first["packet_id"]
    assert ok["packet"]["context_request"] == ok["request_id"] and ok["packet"]["level"] == "L0"
    assert first_path.read_bytes() == first_bytes

    reveal = handle(repo, conn, run_id, req(snap, phase="reveal", level="L2"), candidate=cand)
    assert reveal["status"] == "accepted" and reveal["packet"]["level"] == "L2"
    assert handle(repo, conn, run_id, req(snap, phase="reveal", level="L3"))["code"] == "level_above_plan"

    # every request is recorded write-once, rejected ones too
    rec = json.loads((repo.root / ".maestro" / "runs" / run_id / "context-requests" /
                      f"{wide['request_id']}.json").read_text())
    assert rec["decision"]["code"] == "blind_phase_widening"
    assert handle(repo, conn, run_id, req(snap, level="L1"))["request_id"] == wide["request_id"]


def test_level_caps_snapshot_and_fields(repo):
    run_id, conn, snap = make_run(repo)  # independent slot R-1 at L1; lead L2, worker L1
    v = lambda **kw: context_routing.validate(conn, repo.root, run_id, req(snap, **kw))
    assert v(level="L1")["status"] == "accepted"
    assert v(level="L2")["code"] == "level_above_plan"
    assert v(requester_role="lead", level="L2")["status"] == "accepted"
    assert v(requester_role="lead", level="L3")["code"] == "level_above_plan"
    assert v(requester_role="worker", level="L2")["code"] == "level_above_plan"
    assert v(requester_role="chief", level="L0")["code"] == "role_not_in_plan"
    assert v(snapshot_id="ms-other")["code"] == "snapshot_mismatch"
    assert v(task_id="T-2")["code"] == "unknown_task"
    assert v(slot_id="R-7")["code"] == "unknown_slot"
    assert v(phase="reveal")["code"] == "unknown_phase"
    assert v(purpose=" ")["code"] == "invalid_request"
    assert v(level="L9")["code"] == "invalid_level"


def test_snapshot_required(repo):
    run_id, conn, _ = make_run(repo, snapshot=False)
    out = context_routing.validate(conn, repo.root, run_id, req({"snapshot": {"snapshot_id": None}}))
    assert out["code"] == "snapshot_missing"


def test_a_request_with_its_keys_reordered_is_the_same_record(repo):  # Codex review of F-14
    run_id, conn, snap = make_run(repo)
    r = req(snap, requester_role="lead", level="L1")
    first = handle(repo, conn, run_id, r)
    again = handle(repo, conn, run_id, dict(reversed(list(r.items()))))
    assert again["request_id"] == first["request_id"]
