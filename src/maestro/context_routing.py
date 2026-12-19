"""`flow context request` semantics: validate a request for more context against the frozen plan
and the run's memory snapshot, record it write-once in `context-requests/<request-id>.json`, and
on acceptance build a NEW packet (existing packets are never touched).

Request fields: requester_role ("lead" | "worker" | "reviewer"), job_id, task_id, purpose, level,
snapshot_id, and for reviewers slot_id + phase.

Level caps: lead/worker -> plan.context_defaults[role]; reviewer -> the slot's level, except a
blind slot's initial phase (cap L0: no widening before reveal) and the reveal phase (cap L2; L3
needs a separate approval). The snapshot must be the run's own (plan.memory_ref).
"""

from __future__ import annotations

import json
from pathlib import Path

from . import packets
from . import store
from .artifacts import canonical_json, pretty_json, sha256, write_once

FIELDS = ("requester_role", "job_id", "task_id", "purpose", "level", "snapshot_id")


def _reject(code, reason, cap=None):
    return {"status": "rejected", "code": code, "reason": reason, "cap": cap}


def _recorded_json(conn, root: Path, run_id: str, rel: str):
    data = store.read_frozen(conn, run_id, root / ".maestro" / "runs" / run_id, rel)
    return None if data is None else json.loads(data)


def validate(conn, root: Path, run_id: str, req: dict) -> dict:
    if not isinstance(req, dict) or any(not isinstance(req.get(k), str) or not req[k].strip()
                                        for k in FIELDS if k != "snapshot_id"):
        return _reject("invalid_request", f"required string fields: {list(FIELDS)}")
    if req["level"] not in packets.LEVELS:
        return _reject("invalid_level", f"unknown level {req['level']!r}")
    run = store.get_run(conn, run_id)
    if run["plan_version"] is None:
        return _reject("no_plan", "the run has no submitted plan")
    plan = _recorded_json(conn, root, run_id, f"plan-v{run['plan_version']}.json")
    if plan is None:
        return _reject("plan_unverified", "plan file missing or does not match its recorded hash")
    if not any(t["task_id"] == req["task_id"] for t in plan["tasks"]):
        return _reject("unknown_task", f"task {req['task_id']!r} is not in the plan")
    snap = _recorded_json(conn, root, run_id, plan["memory_ref"])
    snap_id = snap and (snap.get("snapshot") or {}).get("snapshot_id")
    if snap is None:
        return _reject("snapshot_missing", f"{plan['memory_ref']} is not recorded for this run")
    if req.get("snapshot_id") != snap_id:
        return _reject("snapshot_mismatch", "request must use the run's own memory snapshot")

    role = req["requester_role"]
    if role == "reviewer":
        slot = next((s for s in plan["review_slots"] if s["slot_id"] == req.get("slot_id")), None)
        if slot is None or slot["scope_id"] != req["task_id"]:
            return _reject("unknown_slot", "reviewer requests need a slot_id of this task")
        phase = req.get("phase")
        if phase not in slot["phases"]:
            return _reject("unknown_phase", f"phase {phase!r} is not in slot {slot['slot_id']}")
        if phase == "reveal":
            cap = "L2"
        elif slot["mode"] == "blind" and phase == "initial":
            cap = "L0"
        else:
            cap = slot["level"]
    elif role in plan["context_defaults"]:
        cap = plan["context_defaults"][role]
    else:
        return _reject("role_not_in_plan", f"role {role!r} has no context level in the plan")
    if packets.LEVELS.index(req["level"]) > packets.LEVELS.index(cap):
        code = "blind_phase_widening" if cap == "L0" else "level_above_plan"
        return _reject(code, f"level {req['level']} exceeds the allowed {cap}", cap)
    return {"status": "accepted", "code": None, "reason": None, "cap": cap}


def handle(conn, root: Path, run_id: str, req: dict, *, destination: str, candidate=None,
           memory=None, config=None) -> dict:
    """Validate, record, and (if accepted) build a new packet for the request."""
    decision = validate(conn, root, run_id, req)
    request_id = "cr-" + sha256(canonical_json({"request": req, "decision": decision}))[:16]  # a new verdict, a new record
    rel = f"context-requests/{request_id}.json"
    data = pretty_json(json.loads(canonical_json(  # key order of the input never changes the record's bytes
        {"schema_version": 1, "request_id": request_id, "request": req, "decision": decision})))
    with store.tx(conn):
        digest, created = write_once(root / ".maestro" / "runs" / run_id / rel, data)
        store.record_artifact(conn, run_id, rel, digest)
        if created:
            store.append_event(conn, run_id, "context_requested",
                               {"request_id": request_id, "path": rel, "status": decision["status"],
                                "code": decision["code"]})
    out = {"request_id": request_id, **decision, "packet": None}
    if decision["status"] == "accepted":
        role = req["requester_role"]
        if role == "reviewer":
            role = f"reviewer:{req['slot_id']}:{req['phase']}"
        out["packet"] = packets.build_packet(
            conn, root, run_id, task_id=req["task_id"], role=role, level=req["level"],
            destination=destination, candidate=candidate, memory=memory, config=config,
            context_request=request_id)
    return out
