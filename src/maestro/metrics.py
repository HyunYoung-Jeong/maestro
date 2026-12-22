"""`.maestro/runs/<run>/metrics.json`: orchestration metrics of one run, derived only from the state DB
and the run's recorded artifacts. Written when a run ends (`done`, `cancelled`) or is left in
`needs_decision`, together with result.md (result_report); `flow metrics ID` regenerates both.
Same DB -> same bytes (no generation timestamp).

Every metric is {"value": ..., ...}; a value that the recorded data cannot support is null with a
`reason`. Nothing is estimated. Times come from event timestamps (one-second resolution).
"""

from __future__ import annotations

import fcntl
import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import drive, review_routing, reviews, store
from .artifacts import canonical_json, sha256
from .artifacts import pretty_json, replace_file
from .runs import TERMINAL

SCHEMA_VERSION = 1
WRITE_STATES = TERMINAL | {"needs_decision"}


def _m(value, reason: str | None = None, **extra) -> dict:
    return {"value": value, **({"reason": reason} if value is None else {}), **extra}


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _rate(num: int, den: int, why_zero: str, **extra) -> dict:
    return _m(round(num / den, 4) if den else None, why_zero, numerator=num, denominator=den, **extra)


def _pct(xs: list[float], q: float) -> float | None:
    """Nearest-rank percentile."""
    if not xs:
        return None
    xs = sorted(xs)
    return xs[max(0, math.ceil(len(xs) * q) - 1)]


def _plan(conn, root: Path, run) -> dict | None:
    return reviews.plan_of(conn, root, run) if run["plan_version"] else None


def _findings(conn, root: Path, j) -> list[dict]:
    return reviews._findings(conn, root, j) if j["state"] == "done" and j["result_ref"] else []


def _invocations(conn, run_id: str) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM invocations WHERE run_id=? ORDER BY id", (run_id,)):
        res = json.loads(r["result"]) if r["result"] else {}
        extra = res.get("extra") or {}
        out.append({"job_id": r["job_id"], "attempt_id": r["attempt_id"], "role": r["role"], "method": r["method"],
                    "adapter": r["adapter"], "real": r["adapter"] != "fake",
                    "requested_model": res.get("requested_model"), "requested_effort": res.get("requested_effort"),
                    "observed_model": res.get("observed_model"), "observed_effort": res.get("observed_effort"),
                    "fallback": bool(extra.get("fallback")) if r["result"] else None,
                    "ok": None if r["ok"] is None else bool(r["ok"]), "failure": res.get("failure"),
                    "latency_s": res.get("duration_s"), "usage": res.get("usage"),
                    "usage_reason": res.get("usage_reason"), "created_at": r["created_at"]})
    return out


def _usage(rows: list[dict]) -> dict:
    tokens, cost, n_tok, n_cost = Counter(), 0.0, 0, 0
    for r in rows:
        u = r["usage"] or {}
        t = u.get("tokens")
        counts = {k: v for k, v in t.items() if isinstance(v, int) and not isinstance(v, bool)} \
            if isinstance(t, dict) else {}
        if counts:  # an empty or non-numeric token dict is not a reported count
            n_tok += 1
            tokens.update(counts)
        if isinstance(u.get("cost_usd"), (int, float)) and not isinstance(u.get("cost_usd"), bool):
            n_cost += 1
            cost += u["cost_usd"]
    return {"calls": len(rows), "ok": sum(r["ok"] is True for r in rows), "failed": sum(r["ok"] is False for r in rows),
            "in_flight": sum(r["ok"] is None for r in rows), "real_calls": sum(r["real"] for r in rows),
            "tokens": _m(dict(sorted(tokens.items())) if n_tok else None,
                         "no call of this group reported token usage", reported_calls=n_tok),
            "cost_usd": _m(round(cost, 6) if n_cost else None,
                           "no call of this group reported a cost (the Codex and agy CLIs report none)", reported_calls=n_cost,
                           basis="provider-reported estimate, as returned by the CLI")}


def _by_model(rows: list[dict]) -> list[dict]:
    keys = ("role", "method", "adapter", "real", "requested_model", "requested_effort", "observed_model",
            "observed_effort", "fallback")
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault(tuple(r[k] for k in keys), []).append(r)
    out = []
    for k, rs in groups.items():
        lat = [r["latency_s"] for r in rs if isinstance(r["latency_s"], (int, float))]
        jobs = {}
        for r in rs:
            jobs[r["job_id"]] = jobs.get(r["job_id"], False) or r["ok"] is True
        out.append({**dict(zip(keys, k)), "attempts": len(rs), "attempts_ok": sum(r["ok"] is True for r in rs),
                    "attempts_failed": sum(r["ok"] is False for r in rs),
                    "failures": dict(Counter(r["failure"] for r in rs if r["failure"])),
                    "jobs": len(jobs), "jobs_succeeded": sum(jobs.values()),
                    "latency_p50_s": _m(_pct(lat, 0.5), "no latency recorded", n=len(lat)),
                    "latency_p95_s": _m(_pct(lat, 0.95), "no latency recorded", n=len(lat))})
    return out


def _time(run, events: list) -> dict:
    start = _ts(run["created_at"])
    end_ev = next((e for e in reversed(events) if e["to_state"] in TERMINAL), None)
    last = end_ev or (events[-1] if events else None)
    waiting, open_since = 0.0, None
    for e in events:
        if e["to_state"] == "needs_decision":
            open_since = _ts(e["ts"])
        elif e["from_state"] == "needs_decision" and e["to_state"] and open_since is not None:
            waiting += (_ts(e["ts"]) - open_since).total_seconds()
            open_since = None
    elapsed = (_ts(last["ts"]) - start).total_seconds() if last else None
    out = {"started_at": run["created_at"], "ended_at": end_ev["ts"] if end_ev else None,
           "elapsed_s": _m(elapsed, "no events recorded",
                           basis="run creation to its terminal event, or to the last event if not terminal"),
           "waiting_for_decision_s": _m(waiting, basis="closed needs_decision intervals (waiting for a person)")}
    if open_since is not None:
        out["waiting_open_since"] = open_since.isoformat()
    out["active_s"] = _m(elapsed - waiting if elapsed is not None else None, "elapsed is unknown",
                         basis="elapsed minus waiting_for_decision")
    return out


def _integration_inputs(conn, root: Path, run_id: str) -> dict:
    """integration candidate_id -> {task: task candidate_id} (mode C), from the frozen integration records."""
    out = {}
    for (rel,) in conn.execute("SELECT path FROM artifacts WHERE run_id=? AND path LIKE 'integration/%'", (run_id,)):
        doc = reviews._frozen_json(conn, root, run_id, rel)
        out[doc["candidate_id"]] = {t: v["candidate_id"] for t, v in doc["inputs"].items()}
    return out


def _required(conn, root: Path, run_id: str):
    """(pv, scope) -> {(slot_id, phase)} every round of that scope needs, from the frozen plan of pv."""
    cache: dict[int, dict] = {}

    def need(pv: int, scope: str) -> set:
        if pv not in cache:
            plan = reviews._frozen_json(conn, root, run_id, f"plan-v{pv}.json")
            cache[pv] = {}
            for sl in review_routing.required_slots(plan):
                cache[pv].setdefault(sl["scope_id"], set()).update((sl["slot_id"], ph) for ph in sl["phases"])
        return cache[pv].get(scope, set())
    return need


def _complete(need, jobs: list) -> bool:
    """Every required (slot, phase) of the jobs' scope has a done job, and none of them is unfinished."""
    j0 = jobs[0]
    done = {(j["review_slot_id"], j["phase"]) for j in jobs if j["state"] == "done"}
    return all(j["state"] == "done" for j in jobs) and need(j0["plan_version"], j0["scope_id"]) <= done


def _review(conn, root: Path, run_id: str, jobs: list, responses: dict) -> tuple[dict, dict]:
    """(review_effect, by_scope) where by_scope[(pv, scope)][round] = {candidate, findings, complete}.
    A round is complete only when every required phase of every required slot of that scope has a done
    job: a failed, interrupted, unfinished or never-scheduled review is never a clean round."""
    need = _required(conn, root, run_id)
    rows: dict[tuple, list] = {}
    for j in jobs:
        rows.setdefault((j["plan_version"], j["scope_id"], j["round"]), []).append(j)
    by_scope: dict[tuple, dict] = {}
    total, sev, kinds, answered, policy = 0, Counter(), Counter(), Counter(), 0
    fixed: list[tuple] = []
    for j in jobs:
        fs = _findings(conn, root, j)
        rnd = by_scope.setdefault((j["plan_version"], j["scope_id"]), {}).setdefault(
            j["round"], {"candidate": j["candidate_id"], "findings": [], "complete": True})
        rnd["findings"] += fs
        rnd["complete"] = _complete(need, rows[(j["plan_version"], j["scope_id"], j["round"])])
        total += len(fs)
        sev.update(f["severity"] for f in fs)
        kinds.update(f.get("kind", "defect") for f in fs)
        for r in (responses.get(j["job_id"]) or {}).get("responses", []):
            answered[r["status"]] += 1
            policy += r.get("note") == drive.NOTE
            if r["status"] in ("accepted", "fixed"):  # accepted: the author will fix it
                f = next((f for f in fs if f["id"] == r["finding_id"]), None)
                if f:
                    fixed.append((j["plan_version"], j["scope_id"], j["round"], j["candidate_id"], f))
    confirmed = unverifiable = incomplete = 0
    for pv, scope, rnd, cid, f in fixed:
        later = sorted((r, v) for r, v in by_scope[(pv, scope)].items() if r > rnd and v["candidate"] != cid)
        if not later:
            unverifiable += 1
        elif not later[0][1]["complete"]:
            incomplete += 1
        elif not any((g["criterion"], g["location"]) == (f["criterion"], f["location"]) for g in later[0][1]["findings"]):
            confirmed += 1
    effect = {
        "findings": _m(total, by_severity=dict(sev), by_kind=dict(kinds)),
        "answers": _m(sum(answered.values()), by_status=dict(answered), by_drive_policy=policy),
        "findings_confirmed_by_fix": _m(
            confirmed, fixed_answers=len(fixed), not_rereviewed=unverifiable, rereview_incomplete=incomplete,
            basis="answered accepted or fixed, and the next completed review of the same scope on a newer candidate did not "
                  "report the same criterion at the same location (heuristic, not a human label)"),
        "known_defect_recall": _m(None, "no known-defect list is recorded for this run"),
        "false_positives": _m(None, "no ground-truth labels; disputed answers are not confirmed false positives",
                              disputed=answered["disputed"]),
    }
    return effect, by_scope


def _plan_window(events, pv) -> tuple[int, int]:
    """(first, last) event seq of plan version `pv`: from its submit to the next one."""
    subs = [(e["seq"], json.loads(e["payload"]).get("plan_version")) for e in events
            if e["type"] in ("spec_confirmed", "spec_or_plan_changed")]
    start = next((seq for seq, v in subs if v == pv), 0)
    end = next((seq for seq, v in subs if seq > start), float("inf"))
    return start, end


def _validated(events, pv, candidate_id: str) -> bool | None:
    """The first validation of the candidate under plan `pv` (a candidate id has no plan version: the
    same commit may be validated again under another plan's checks); None if there was none."""
    start, end = _plan_window(events, pv)
    for e in events:
        if start < e["seq"] < end and e["type"] in ("validation_recorded", "task_ready"):
            p = json.loads(e["payload"])
            failed = p.get("checks") if e["type"] == "validation_recorded" else p.get("missing_evidence")
            if failed and all(c.get("status") == "passed" or c.get("reason") == "compute_budget" for c in failed) \
                    and any(c.get("reason") == "compute_budget" for c in failed):
                continue  # waited for compute approval (ADR-0026): the checks never ran, not a failure
            if p.get("candidate_id") == candidate_id:
                return p["passed"] if e["type"] == "validation_recorded" else p.get("status") == "ready"
    return None


def _first_pass(conn, root: Path, run_id: str, plan, jobs: list, pv, events) -> dict:
    integ = _integration_inputs(conn, root, run_id)
    need = _required(conn, root, run_id)
    tasks, num, den = {}, 0, 0
    for t in (plan or {}).get("tasks", []):
        tid = t["task_id"]
        first = conn.execute("SELECT candidate_id FROM candidates WHERE run_id=? AND plan_version=? AND task_id=?"
                             " ORDER BY created_at, rowid LIMIT 1", (run_id, pv, tid)).fetchone()
        val = first and _validated(events, pv, first[0])
        if val is None:
            tasks[tid] = _m(None, "its first candidate was never validated under this plan")
            continue
        if not val:
            tasks[tid] = _m(False, basis="its first candidate failed the registered checks")
            den += 1
            continue
        # reviews of exactly that candidate (mode C: of an integration built from it)
        own = [j for j in jobs if j["plan_version"] == pv and j["scope_id"] == tid
               and integ.get(j["candidate_id"], {tid: j["candidate_id"]}).get(tid) == first[0]]
        if not own:
            tasks[tid] = _m(None, "its first candidate passed the checks but was never reviewed")
            continue
        rnd = [j for j in own if j["round"] == min(x["round"] for x in own)]
        if not _complete(need, rnd):
            tasks[tid] = _m(None, "the first review of its first candidate did not finish (a required phase is "
                                  "unfinished or never ran): " + ", ".join(sorted({j["state"] for j in rnd})))
            continue
        ok = not any(_findings(conn, root, j) for j in rnd)
        tasks[tid] = _m(ok)
        num, den = num + ok, den + 1
    return _rate(num, den, "no task's first candidate was both validated and reviewed to completion", tasks=tasks,
                 basis="first candidate passed the registered checks and the first review of that same candidate "
                       "found nothing")


def _rework(conn, run_id: str, plan, jobs: list, pv, events) -> dict:
    scope_of = {j["job_id"]: j["scope_id"] for j in jobs if j["plan_version"] == pv}
    first_finding: dict[str, int] = {}
    cand_seen: dict[str, list[tuple[int, str]]] = {}
    for e in events:
        p = json.loads(e["payload"])
        if e["type"] == "review_job_done" and p.get("findings") and p.get("job_id") in scope_of:
            first_finding.setdefault(scope_of[p["job_id"]], e["seq"])
        elif e["type"] in ("candidates_submitted", "candidate_ready") and p.get("candidate_sha"):
            cand_seen.setdefault(p.get("task_id"), []).append((e["seq"], p["candidate_sha"]))
    submitted = reworked = 0
    for t in (plan or {}).get("tasks", []):
        tid = t["task_id"]
        if not conn.execute("SELECT 1 FROM candidates WHERE run_id=? AND plan_version=? AND task_id=?",
                            (run_id, pv, tid)).fetchone():
            continue
        submitted += 1
        f = first_finding.get(tid)
        seen = cand_seen.get(tid, [])
        before = {sha for seq, sha in seen if f is not None and seq < f}
        reworked += f is not None and any(seq > f and sha not in before for seq, sha in seen)
    changes = sum(e["type"] == "spec_or_plan_changed" for e in events)
    return _rate(reworked, submitted, "no task submitted a candidate", requirement_changes=changes,
                 basis="tasks that submitted a new candidate SHA after the first review finding in their scope (event "
                       "order; a re-submitted identical commit is not rework) / "
                       "tasks that submitted one, under the current plan; requirement changes (new plan versions) "
                       "are counted apart")


def _human(conn, run_id: str, events) -> dict:
    qs = conn.execute("SELECT route, state, resolution_source FROM questions WHERE run_id=?", (run_id,)).fetchall()
    parks = Counter(json.loads(e["payload"]).get("reason") for e in events if e["to_state"] == "needs_decision")
    return {"questions": _m(len(qs), by_route=dict(Counter(q["route"] for q in qs)),
                            by_state=dict(Counter(q["state"] for q in qs)),
                            resolved_by=dict(Counter(q["resolution_source"] for q in qs if q["resolution_source"]))),
            "decisions_needed": _m(sum(parks.values()), by_reason=dict(parks)),
            "run_decisions": _m(sum(e["type"] == "run_decision_recorded" for e in events)),
            "misclassifications": _m(None, "needs human labels of question routes"),
            "human_correction_time_s": _m(None, "reading and correction time is not recorded"),
            "resume_latency_s": _m(None, "not recorded: a resume follows a person's command, not a timed event")}


def compute(root: Path, conn, run_id: str) -> dict:
    """One consistent read: every table is read in a single read transaction (one WAL snapshot)."""
    if conn.in_transaction:
        return _compute(root, conn, run_id)
    conn.execute("BEGIN")
    try:
        return _compute(root, conn, run_id)
    finally:
        conn.execute("ROLLBACK")  # read-only


def _labels(pinned: str | None, inv: list[dict]) -> dict:
    real = sum(r["real"] for r in inv)
    out = {"adapters_mode": pinned, "real_calls": real, "fake_calls": len(inv) - real}
    if pinned is None:
        return {**out, "result": None, "reason": "no plan submitted: the adapters mode was never pinned"}
    contradicting = real if pinned == "fake" else len(inv) - real
    return {**out, "result": "mixed" if contradicting else pinned,
            "basis": "the run's pinned adapters mode, checked against every invocation's adapter"}


def _agent_time(inv: list[dict]) -> dict:
    lat = [r["latency_s"] for r in inv if isinstance(r["latency_s"], (int, float)) and not isinstance(r["latency_s"], bool)]
    return _m(round(sum(lat), 3) if lat else None,
              "no model call was made" if not inv else "no call reported a duration",
              reported_calls=len(lat), missing_calls=len(inv) - len(lat), partial=bool(lat) and len(lat) < len(inv),
              basis="sum of reported call latencies (missing ones excluded, never 0); calls may overlap, so this "
                    "can exceed the elapsed time")


def _fingerprint(conn, run_id: str) -> dict:
    """Invocation rows change without an event (inserted, then finished): (rows, finished, hash)."""
    rows = [tuple(r) for r in conn.execute("SELECT id, ok, result FROM invocations WHERE run_id=? ORDER BY id", (run_id,))]
    return {"rows": len(rows), "finished": sum(r[1] is not None for r in rows),
            "sha256": sha256(canonical_json([list(r) for r in rows]))}


def _key(doc) -> tuple | None:
    """Monotonic order of documents: (last_event_seq, invocation rows, finished rows); None if malformed."""
    try:
        seq, fp = doc["last_event_seq"], doc["invocation_fingerprint"]
        key = (0 if seq is None else seq, fp["rows"], fp["finished"])
    except (TypeError, KeyError):
        return None
    return key if all(isinstance(k, int) and not isinstance(k, bool) for k in key) else None


def _compute(root: Path, conn, run_id: str) -> dict:
    run = store.get_run(conn, run_id)
    pv = run["plan_version"]
    plan = _plan(conn, root, run)
    routing = reviews._frozen_json(conn, root, run_id, f"routing-v{pv}.json") if pv else {}
    events = conn.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
    jobs = conn.execute("SELECT * FROM review_jobs WHERE run_id=? ORDER BY plan_version, round, review_slot_id, phase",
                        (run_id,)).fetchall()
    responses = {r["job_id"]: json.loads(r["doc"]) for r in conn.execute(
        "SELECT job_id, doc FROM responses WHERE run_id=? AND stale=0", (run_id,))}
    inv = _invocations(conn, run_id)
    effect, by_scope = _review(conn, root, run_id, jobs, responses)
    origins = []
    for e in events:
        o = json.loads(e["payload"]).get("runtime")
        if o is not None and o not in origins:
            origins.append(o)
    drives = [json.loads(e["payload"]) for e in events if e["type"] in ("drive_started", "drive_stopped")]
    roles = {}
    for r in inv:
        roles.setdefault(r["role"], []).append(r)
    return {
        "schema_version": SCHEMA_VERSION, "run_id": run_id, "state": run["state"],
        "last_event_seq": events[-1]["seq"] if events else None,
        "invocation_fingerprint": _fingerprint(conn, run_id),
        "mode": plan and plan["mode"], "plan_version": pv, "brief_version": run["brief_version"],
        "adapters_mode": routing.get("adapters_mode"), "review_isolation": reviews._isolation(conn, root, run_id, pv) if pv else None,
        "labels": _labels(routing.get("adapters_mode"), inv),
        "runtime_origins": origins,
        "driver": {"policy": next((d["policy"] for d in drives if "policy" in d), None), "runs": sum(
            1 for e in events if e["type"] == "drive_started"),
            "last_stop": next((d.get("outcome") for d in reversed(drives) if "outcome" in d), None)},
        "first_pass_rate": _first_pass(conn, root, run_id, plan, jobs, pv, events),
        "review_effect": effect,
        "rework_rate": _rework(conn, run_id, plan, jobs, pv, events),
        "human_intervention": _human(conn, run_id, events),
        "time": {**_time(run, events), "agent_time_sum_s": _agent_time(inv)},
        "usage": {"by_role": {k: _usage(v) for k, v in sorted(roles.items())}, "total": _usage(inv),
                  "parent_child_overlap": "none: each invocation row is one CLI call, counted once"},
        "by_role_model": _by_model(inv),
        "invocations": [{k: v for k, v in r.items() if k not in ("usage", "created_at")} for r in inv],
    }


def path(root: Path, run_id: str) -> Path:
    return reviews._run_dir(root, run_id) / "metrics.json"


def result_path(root: Path, run_id: str) -> Path:
    return reviews._run_dir(root, run_id) / "result.md"


def _snapshot(root: Path, conn, run_id: str) -> tuple[dict, bytes | None, Exception | None]:
    """metrics doc and result.md bytes from one read transaction; a result.md render error is returned,
    so metrics.json is still written."""
    from . import result_report, specialists  # late: specialists imports this package's modules
    own = not conn.in_transaction
    if own:
        specialists.hash_gates(root, conn, store.get_run(conn, run_id))
        conn.execute("BEGIN")
    try:
        doc = _compute(root, conn, run_id)
        try:
            md = result_report.render(root, conn, run_id, doc, _invocations(conn, run_id)).encode("utf-8")
            return doc, md, None
        except Exception as e:  # noqa: BLE001 - re-raised by write() after metrics.json is safe
            return doc, None, e
    finally:
        if own:
            conn.execute("ROLLBACK")  # read-only


def write(root: Path, conn, run_id: str) -> Path:
    """Regenerate metrics.json and result.md from the DB (idempotent: unchanged data rewrites the same
    bytes; a missing file is recreated; no model call). Both are atomic (tmp + os.replace) under a lock
    file; a document from an older snapshot (lower last_event_seq, or fewer invocation rows or finished
    rows) never replaces a newer one; equal keys with different invocation data are rewritten (the latest
    data wins). result.md is written after metrics.json, from the same snapshot; if rendering it fails,
    metrics.json is still written and the error is raised (the next write recreates result.md)."""
    out, res = path(root, run_id), result_path(root, run_id)
    doc, md, err = _snapshot(root, conn, run_id)
    data = pretty_json(doc)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out.with_name(out.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            old = json.loads(out.read_bytes())
        except (OSError, ValueError):
            old = None
        mine, theirs = _key(doc), _key(old)
        newer = theirs is None or mine > theirs or (
            mine == theirs and old["invocation_fingerprint"]["sha256"] != doc["invocation_fingerprint"]["sha256"])
        if newer and (not out.is_file() or out.read_bytes() != data):  # a malformed document is replaced
            replace_file(out, data)
        current = newer or mine == theirs  # same snapshot as the file on disk: recreate a missing result.md
        if md is not None and current and (not res.is_file() or res.read_bytes() != md):
            replace_file(res, md)
    if err is not None:
        raise err
    return out
