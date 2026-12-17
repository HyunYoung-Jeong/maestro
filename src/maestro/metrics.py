"""`.maestro/runs/<run>/metrics.json`: orchestration metrics of one run, derived only from the state DB
and the run's recorded artifacts. Written when a run ends (`done`, `cancelled`) or is left in
`needs_decision`; `flow metrics ID` regenerates it. Same DB -> same bytes (no generation timestamp).

Every metric is {"value": ..., ...}; a value that the recorded data cannot support is null with a
`reason`. Nothing is estimated. Times come from event timestamps (one-second resolution).
"""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import drive, reviews, store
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
        if isinstance(t, dict):
            n_tok += 1
            tokens.update({k: v for k, v in t.items() if isinstance(v, int) and not isinstance(v, bool)})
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


def _review(conn, root: Path, run_id: str, jobs: list, responses: dict) -> tuple[dict, dict]:
    """(review_effect, per-(pv, scope) round findings) over every done review job."""
    by_scope: dict[tuple, dict] = {}  # (pv, scope) -> {round: (candidate_id, findings)}
    total, sev, answered, policy = 0, Counter(), Counter(), 0
    fixed: list[tuple] = []
    for j in jobs:
        fs = _findings(conn, root, j)
        rnd = by_scope.setdefault((j["plan_version"], j["scope_id"]), {}).setdefault(j["round"], [j["candidate_id"], []])
        rnd[1] += fs
        total += len(fs)
        sev.update(f["severity"] for f in fs)
        for r in (responses.get(j["job_id"]) or {}).get("responses", []):
            answered[r["status"]] += 1
            policy += r.get("note") == drive.NOTE
            if r["status"] == "fixed":
                f = next((f for f in fs if f["id"] == r["finding_id"]), None)
                if f:
                    fixed.append((j["plan_version"], j["scope_id"], j["round"], j["candidate_id"], f))
    confirmed = unverifiable = 0
    for pv, scope, rnd, cid, f in fixed:
        later = sorted((r, v) for r, v in by_scope[(pv, scope)].items() if r > rnd and v[0] != cid)
        if not later:
            unverifiable += 1
        elif not any((g["criterion"], g["location"]) == (f["criterion"], f["location"]) for g in later[0][1][1]):
            confirmed += 1
    effect = {
        "findings": _m(total, by_severity=dict(sev)),
        "answers": _m(sum(answered.values()), by_status=dict(answered), by_drive_policy=policy),
        "findings_confirmed_by_fix": _m(
            confirmed, fixed_answers=len(fixed), not_rereviewed=unverifiable,
            basis="answered fixed, and the next review of the same scope on a newer candidate did not report the "
                  "same criterion at the same location (heuristic, not a human label)"),
        "known_defect_recall": _m(None, "no known-defect list is recorded for this run"),
        "false_positives": _m(None, "no ground-truth labels; disputed answers are not confirmed false positives",
                              disputed=answered["disputed"]),
    }
    return effect, by_scope


def _first_pass(conn, run_id: str, plan, by_scope: dict, pv) -> dict:
    tasks, num, den = {}, 0, 0
    for t in (plan or {}).get("tasks", []):
        tid = t["task_id"]
        first = conn.execute("SELECT candidate_id FROM candidates WHERE run_id=? AND plan_version=? AND task_id=?"
                             " ORDER BY created_at, rowid LIMIT 1", (run_id, pv, tid)).fetchone()
        val = first and conn.execute("SELECT passed FROM validations WHERE run_id=? AND candidate_id=? AND passed IS"
                                     " NOT NULL ORDER BY id LIMIT 1", (run_id, first[0])).fetchone()
        rounds = by_scope.get((pv, tid), {})
        if val is None:
            tasks[tid] = _m(None, "its first candidate was never validated")
            continue
        if val[0] and not rounds:
            tasks[tid] = _m(None, "its first candidate passed the checks but was never reviewed")
            continue
        ok = bool(val[0]) and not rounds[min(rounds)][1]
        tasks[tid] = _m(ok)
        num, den = num + ok, den + 1
    return _rate(num, den, "no task's first candidate was both validated and reviewed", tasks=tasks,
                 basis="first candidate passed the registered checks and its first review round found nothing")


def _rework(conn, run_id: str, plan, by_scope: dict, pv, events) -> dict:
    submitted = reworked = 0
    for t in (plan or {}).get("tasks", []):
        cands = conn.execute("SELECT COUNT(*) FROM candidates WHERE run_id=? AND plan_version=? AND task_id=?",
                             (run_id, pv, t["task_id"])).fetchone()[0]
        if not cands:
            continue
        submitted += 1
        rounds = by_scope.get((pv, t["task_id"]), {})
        reworked += cands > 1 and any(fs for _, fs in rounds.values())
    changes = sum(e["type"] == "spec_or_plan_changed" for e in events)
    return _rate(reworked, submitted, "no task submitted a candidate", requirement_changes=changes,
                 basis="tasks with a later candidate after a review finding in their scope / tasks that submitted "
                       "one, under the current plan; requirement changes (new plan versions) are counted apart")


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
    real = [r for r in inv if r["real"]]
    return {
        "schema_version": SCHEMA_VERSION, "run_id": run_id, "state": run["state"],
        "last_event_seq": events[-1]["seq"] if events else None,
        "mode": plan and plan["mode"], "plan_version": pv, "brief_version": run["brief_version"],
        "adapters_mode": routing.get("adapters_mode"), "review_isolation": reviews._isolation(conn, root, run_id, pv) if pv else None,
        "labels": {"real_calls": len(real), "fake_calls": len(inv) - len(real),
                   "result": "real" if real and len(real) == len(inv) else "fake" if not real else "mixed"},
        "runtime_origins": origins,
        "driver": {"policy": next((d["policy"] for d in drives if "policy" in d), None), "runs": sum(
            1 for e in events if e["type"] == "drive_started"),
            "last_stop": next((d.get("outcome") for d in reversed(drives) if "outcome" in d), None)},
        "first_pass_rate": _first_pass(conn, run_id, plan, by_scope, pv),
        "review_effect": effect,
        "rework_rate": _rework(conn, run_id, plan, by_scope, pv, events),
        "human_intervention": _human(conn, run_id, events),
        "time": {**_time(run, events), "agent_time_sum_s": _m(
            round(sum(r["latency_s"] for r in inv if isinstance(r["latency_s"], (int, float))), 3) if inv else None,
            "no model call was made",
            basis="sum of call latencies; calls may overlap, so this can exceed the elapsed time")},
        "usage": {"by_role": {k: _usage(v) for k, v in sorted(roles.items())}, "total": _usage(inv),
                  "parent_child_overlap": "none: each invocation row is one CLI call, counted once"},
        "by_role_model": _by_model(inv),
        "invocations": [{k: v for k, v in r.items() if k not in ("usage", "created_at")} for r in inv],
    }


def path(root: Path, run_id: str) -> Path:
    return reviews._run_dir(root, run_id) / "metrics.json"


def write(root: Path, conn, run_id: str) -> Path:
    """Regenerate metrics.json from the DB (idempotent: unchanged data rewrites the same bytes)."""
    out = path(root, run_id)
    data = pretty_json(compute(root, conn, run_id))
    if not out.is_file() or out.read_bytes() != data:
        replace_file(out, data)
    return out
