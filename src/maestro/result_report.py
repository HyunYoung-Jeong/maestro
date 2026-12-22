"""`.maestro/runs/<run>/result.md`: the human-readable final result of one run, rendered from the same
read snapshot as metrics.json (`metrics.write` writes both; `flow metrics ID` regenerates both and never
calls a model). Everything here is read from the state DB and the run's frozen artifacts; a value the
records do not hold is printed as "not reported", never 0. Same DB -> same bytes.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import review_routing, reviews, specialists, store

NR = "not reported"


def _v(x) -> str:
    return NR if x is None else str(x)


def _cell(x) -> str:
    return _v(x).replace("|", "\\|").replace("\n", " ")


def _table(head: list[str], rows: list[list]) -> list[str]:
    if not rows:
        return ["none recorded"]
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + \
        ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]


def _short(sha) -> str:
    return sha[:12] if isinstance(sha, str) else _v(sha)


def _frozen(conn, root: Path, run_id: str, rel: str) -> dict | None:
    data = store.read_frozen(conn, run_id, reviews._run_dir(root, run_id), rel)
    return json.loads(data) if data is not None else None


def final_candidate(conn, run, plan) -> tuple[dict | None, str]:
    """(candidate row, source): the candidate `completion_verified` recorded for a done run, else the latest
    candidate of the reviewed task under the current plan."""
    run_id = run["run_id"]
    ev = conn.execute("SELECT payload FROM events WHERE run_id=? AND type='completion_verified' ORDER BY seq DESC"
                      " LIMIT 1", (run_id,)).fetchone()
    if ev and run["state"] == "done":
        cid = json.loads(ev[0])["candidate_id"]
        row = conn.execute("SELECT * FROM candidates WHERE run_id=? AND candidate_id=? ORDER BY seq DESC LIMIT 1",
                           (run_id, cid)).fetchone()
        return (dict(row) if row else {"candidate_id": cid, "candidate_sha": json.loads(ev[0])["candidate_sha"]},
                "completion_verified event")
    if plan is None:
        return None, "no plan submitted"
    row = reviews.latest_candidate(conn, run_id, run["plan_version"], reviews.review_task(plan))
    return (dict(row) if row else None), "latest candidate (the run did not complete)"


def render(root: Path, conn, run_id: str, doc: dict, inv: list[dict]) -> str:
    """Markdown for `run_id`. Call inside the read transaction `doc` (metrics.compute) and `inv`
    (metrics._invocations) came from, so every number agrees with metrics.json."""
    run = store.get_run(conn, run_id)
    brief = _frozen(conn, root, run_id, f"brief-v{run['brief_version']}.json") if run["brief_version"] else None
    plan = _frozen(conn, root, run_id, f"plan-v{run['plan_version']}.json") if run["plan_version"] else None
    final, final_src = final_candidate(conn, run, plan)
    jobs = conn.execute("SELECT * FROM review_jobs WHERE run_id=? ORDER BY plan_version, round, review_slot_id,"
                        " phase", (run_id,)).fetchall()
    cand_sha = {r["candidate_id"]: r["candidate_sha"] for r in conn.execute(
        "SELECT candidate_id, candidate_sha FROM candidates WHERE run_id=?", (run_id,))}
    responses = {r["job_id"]: json.loads(r["doc"]) for r in conn.execute(
        "SELECT job_id, doc FROM responses WHERE run_id=? AND stale=0", (run_id,))}
    findings = {j["job_id"]: (_frozen(conn, root, run_id, j["result_ref"]) or {}).get("findings", [])
                for j in jobs if j["state"] == "done" and j["result_ref"]}
    L = [f"# Run result: {run_id}", "",
         f"- Goal: {_v(brief and brief['goal'])}",
         f"- Final state: **{run['state']}**",
         f"- Mode: {_v(doc['mode'])}; brief v{_v(run['brief_version'])}, plan v{_v(run['plan_version'])}",
         f"- Adapters: {_v(doc['labels'].get('result'))} ({doc['labels']['real_calls']} real calls, "
         f"{doc['labels']['fake_calls']} fake calls)",
         f"- Source: state DB up to event seq {_v(doc['last_event_seq'])}, the same snapshot as metrics.json "
         f"(invocation fingerprint {doc['invocation_fingerprint']['sha256'][:12]})", ""]

    # --- final candidate -------------------------------------------------------------------------
    last_round = [j for j in jobs if run["plan_version"] and j["plan_version"] == run["plan_version"]]
    last_round = [j for j in last_round if j["round"] == max(x["round"] for x in last_round)] if last_round else []
    reviewed = sorted({cand_sha.get(j["candidate_id"]) for j in last_round} - {None})
    L += ["## Final candidate", ""]
    if final is None:
        L += ["No candidate was submitted.", ""]
    else:
        fsha = final["candidate_sha"]
        L += [f"- Final candidate SHA: `{fsha}` ({final_src}; candidate id `{final['candidate_id'][:16]}`)",
              f"- Reviewed SHA (last review round): " + (", ".join(f"`{s}`" for s in reviewed) or NR)
              + (f" (round {last_round[0]['round']})" if last_round else ""),
              f"- Final and reviewed SHA match: {'yes' if reviewed == [fsha] else 'no'}"]
        for name in ("candidate.json", "change.diff"):
            rel = f"{final['path']}/{name}" if final.get("path") else None
            L.append(f"- `{name}` sha256: `{_v(rel and store.artifact_sha(conn, run_id, rel))}`")
        L.append("")

    # --- acceptance criteria -----------------------------------------------------------------------
    final_val, checks, damage = None, [], []
    if final is not None and plan is not None:  # the one its last review round used
        final_val = reviews._validation_of(conn, run_id, final["candidate_id"])
        if final_val and not final_val["passed"]:
            final_val = None
        if final_val:  # read: this is a read transaction, no writer waits while a file is hashed
            checks, damage = reviews.evidence_shown(root, conn, run_id, plan, final["candidate_sha"], final_val,
                                                    read=True)
    why = ", ".join(sorted({p["reason"] for p in damage}))
    evidence = f"validation #{final_val['id']}: damaged or unchecked record ({why}); its results are not shown" \
        if damage else \
        "; ".join(f"validation #{final_val['id']} {c.get('check')}: {c.get('status')}"
                         f" (exit {_v(c.get('exit_code'))}, candidate `{_short(c.get('candidate_sha'))}`,"
                         f" log sha256 `{_short(c.get('log_sha256'))}`)"
                         + (f", metrics {json.dumps(c['metrics'], sort_keys=True)}" if "metrics" in c else "")
                         + (f", {len(c['outputs'])} output files" if isinstance(c.get("outputs"), list) else "")
                         for c in checks) if final_val \
        else "no passed validation of the final candidate's review is on record"
    tasks_of: dict[str, list[str]] = {}
    for t in (plan or {}).get("tasks", []):
        for ac in t["criteria"]:
            tasks_of.setdefault(ac, []).append(t["task_id"])
    rows = []
    for a in (brief or {}).get("acceptance", []):
        scopes = tasks_of.get(a["id"], [])
        cover = [j for j in jobs if final and j["candidate_id"] == final["candidate_id"] and j["scope_id"] in scopes]
        rows.append([a["id"], f"given {a['given']}, when {a['when']}, then {a['then']}", ", ".join(scopes) or NR,
                     evidence, ", ".join(f"{j['job_id']} (round {j['round']} {j['review_slot_id']}/{j['phase']} by "
                                         f"{j['reviewer']}: {j['state']}, {len(findings.get(j['job_id'], []))} findings)"
                                         for j in cover) or "no review of the final candidate"])
    L += ["## Acceptance criteria", ""] + _table(
        ["AC", "Criterion", "Tasks", "Validation evidence (final candidate)", "Reviews of the final candidate"],
        rows) + [""]

    # --- validations and reviews ------------------------------------------------------------------
    # ponytail: only the final candidate's evidence is hashed again; of the others the stored record is checked
    history = [(v, damage if final_val and v["id"] == final_val["id"] else reviews._stored_problems(conn, run_id, v))
               for v in conn.execute("SELECT * FROM validations WHERE run_id=? ORDER BY id", (run_id,)).fetchall()]
    L += ["## Validation history", ""] + _table(
        ["#", "Candidate SHA", "Passed", "Checks"],
        [[v["id"], _short(cand_sha.get(v["candidate_id"])),
          "damaged record" if bad else {1: "yes", 0: "no"}.get(v["passed"], "in progress"),
          "not shown" if bad else ", ".join(f"{c.get('check')}={c.get('status')}"
                                            for c in reviews.recorded_checks(v["results"]))]
         for v, bad in history]) + [""]
    L += ["## Review history", ""] + _table(
        ["Job", "Plan", "Round", "Scope", "Slot/phase", "Reviewer (role)", "Candidate SHA", "State", "Findings"],
        [[j["job_id"], j["plan_version"], j["round"], j["scope_id"], f"{j['review_slot_id']}/{j['phase']}",
          f"{j['reviewer']} ({j['role']})", _short(cand_sha.get(j["candidate_id"])), j["state"],
          len(findings[j["job_id"]]) if j["job_id"] in findings else NR] for j in jobs]) + [""]

    # --- findings ------------------------------------------------------------------------------------
    rows = []
    verified = {(f["job_id"], f["finding_id"]): ev["candidate_sha"] for (p,) in conn.execute(
        "SELECT payload FROM events WHERE run_id=? AND type='findings_fix_verified'", (run_id,))
        for ev in [json.loads(p)] for f in ev["findings"]}
    for j in jobs:
        answers = {r["finding_id"]: r for r in (responses.get(j["job_id"]) or {}).get("responses", [])}
        later = [x for x in jobs if (x["plan_version"], x["scope_id"]) == (j["plan_version"], j["scope_id"])
                 and x["round"] > j["round"] and x["candidate_id"] != j["candidate_id"] and x["job_id"] in findings]
        nxt = [x for x in later if x["round"] == min(y["round"] for y in later)] if later else []
        for f in findings.get(j["job_id"], []):
            ans = answers.get(f["id"])
            if not nxt:
                after = "no later review of a newer candidate"
            else:
                again = any((g["criterion"], g["location"]) == (f["criterion"], f["location"])
                            for x in nxt for g in findings[x["job_id"]])
                after = (f"round {nxt[0]['round']} on `{_short(cand_sha.get(nxt[0]['candidate_id']))}`: "
                         + ("re-reported" if again else "not re-reported (same criterion and location)"))
            fix = verified.get((j["job_id"], f["id"]))
            kind = f.get("kind", "defect")
            unanswered = "not a fix: withheld from this blind reviewer" if j["level"] == "L0" else "not a fix: evidence"
            rows.append([f["id"], j["job_id"], j["round"], kind, f["severity"], f["criterion"], f["location"],
                         ans["status"] if ans else unanswered if kind == review_routing.MISSING_EVIDENCE
                         else "no response recorded", after,
                         f"verified on `{_short(fix)}`" if fix else "not verified"])
    L += ["## Findings and their handling", "",
          "The response is the status the lead recorded (accepted = will fix); a fix counts as verified only when a "
          "later candidate passed its checks and its own review completed the run (`findings_fix_verified`).", ""] + _table(
        ["Finding", "Job", "Round", "Kind", "Severity", "Criterion", "Location", "Recorded response", "Next review",
         "Fix (findings_fix_verified)"],
        rows) + [""]

    # --- roles and contributions -----------------------------------------------------------------------
    task_of = {r["job_id"]: r["task_id"] for r in conn.execute("SELECT job_id, task_id FROM lead_calls WHERE run_id=?",
                                                                 (run_id,))}
    phase_of = {j["job_id"]: j["phase"] for j in jobs}
    groups: dict[tuple, list] = {}
    for r in inv:
        if r["method"] == "implement":
            key = ("lead", r["role"], f"task {task_of.get(r['job_id'], NR)}")
        elif r["method"] == "review":
            key = ("reviewer", r["role"], f"phase {phase_of.get(r['job_id'], NR)}")
        else:
            key = ("other", r["role"], f"method {r['method']}")
        groups.setdefault(key, []).append(r)
    L += ["## Roles and contributions", ""] + _table(
        ["Kind", "Role", "Unit", "Calls", "OK", "Failed", "In flight"],
        [[*k, len(rs), sum(r["ok"] is True for r in rs), sum(r["ok"] is False for r in rs),
          sum(r["ok"] is None for r in rs)] for k, rs in sorted(groups.items())]) + [""]
    L += ["### Delegations (workers)", ""] + _table(
        ["Worker task", "Parent", "Lead", "Owned paths", "Worker checks (ok/total)"],
        [[d["task_id"], d["parent_task_id"], d["lead"], ", ".join(json.loads(d["owned_paths"])) or "read-only",
          "{}/{}".format(*conn.execute("SELECT COALESCE(SUM(ok),0), COUNT(*) FROM worker_checks WHERE run_id=? AND"
                                       " task_id=?", (run_id, d["task_id"])).fetchone())]
         for d in conn.execute("SELECT * FROM delegations WHERE run_id=? ORDER BY task_id", (run_id,))]) + [""]

    # --- specialists --------------------------------------------------------------------------------
    srows, drows = [], []
    for s in conn.execute("SELECT * FROM specialist_jobs WHERE run_id=? ORDER BY job_id", (run_id,)):
        srows.append([s["job_id"], s["kind"], s["role"], "yes" if s["required"] else "no", s["revision"], s["state"],
                      s["writer_adapter"], specialists.gate_status(root, conn, run, s)["status"]])
    for d in conn.execute("SELECT * FROM document_reviews WHERE run_id=? ORDER BY job_id, created_at, rowid",
                          (run_id,)):
        drows.append([d["job_id"], d["revision"], d["reviewer"], d["adapter"], d["blocking"], _short(d["doc_sha256"])])
    L += ["## Specialist jobs", ""] + _table(
        ["Job", "Kind", "Role", "Required", "Revision", "State", "Writer adapter", "Gate"], srows) + [""]
    L += ["### Document reviews", ""] + _table(
        ["Job", "Revision", "Reviewer", "Adapter", "Blocking findings", "Document sha256"], drows) + [""]

    # --- questions, decisions, resumes ------------------------------------------------------------------
    applied = {}
    for a in conn.execute("SELECT question_id, source, created_at FROM question_answers WHERE run_id=? AND"
                          " outcome='applied' ORDER BY id", (run_id,)):
        applied.setdefault(a["question_id"], a)
    decided = {d["question_id"]: d for d in conn.execute("SELECT * FROM question_decisions WHERE run_id=?", (run_id,))}
    qrows = []
    for q in conn.execute("SELECT * FROM questions WHERE run_id=? ORDER BY n", (run_id,)):
        a, d = applied.get(q["question_id"]), decided.get(q["question_id"])
        qrows.append([q["question_id"], q["task_id"], q["route"], q["state"], a["source"] if a else NR,
                      d and d["resolution_source"], d and d["choice"], d and d["created_at"]])
    L += ["## Questions, decisions and resumes", ""] + _table(
        ["Question", "Task", "Route", "State", "Answer source (terminal/slack)", "Resolved by", "Choice",
         "Applied at"], qrows) + [""]
    resumed = [[e["seq"], e["ts"], (p := json.loads(e["payload"])).get("task_id"), p.get("resume_point"),
                ", ".join(p.get("resume_keys", []))]
               for e in conn.execute("SELECT * FROM events WHERE run_id=? AND type='task_resumed' ORDER BY seq",
                                     (run_id,))]
    L += ["### Task resumes", ""] + _table(["Event", "At", "Task", "Resume point", "Resume keys"], resumed) + [""]
    parks = [[e["seq"], e["ts"], json.loads(e["payload"]).get("reason")] for e in conn.execute(
        "SELECT * FROM events WHERE run_id=? AND to_state='needs_decision' ORDER BY seq", (run_id,))]
    L += ["### Runs parked for a decision", ""] + _table(["Event", "At", "Reason"], parks) + [""]

    # --- model calls --------------------------------------------------------------------------------
    L += ["## Model calls", ""] + _table(
        ["#", "Job", "Role", "Method", "Adapter", "Requested model/effort", "Observed model/effort", "Fallback",
         "OK", "Duration s", "Cost USD"],
        [[i, r["job_id"], r["role"], r["method"], r["adapter"],
          f"{_v(r['requested_model'])} / {_v(r['requested_effort'])}",
          f"{_v(r['observed_model'])} / {_v(r['observed_effort'])}", _v(r["fallback"]),
          {True: "yes", False: f"no ({r['failure']})", None: "in flight"}[r["ok"]], _v(r["latency_s"]),
          _v((r["usage"] or {}).get("cost_usd"))] for i, r in enumerate(inv, 1)]) + [""]

    # --- usage and time -----------------------------------------------------------------------------
    tot, t = doc["usage"]["total"], doc["time"]
    L += ["## Usage, cost and time", "",
          f"- Calls: {tot['calls']} ({tot['ok']} ok, {tot['failed']} failed, {tot['in_flight']} in flight; "
          f"{tot['real_calls']} real)",
          f"- Cost USD: {_v(tot['cost_usd']['value'])} (reported by {tot['cost_usd']['reported_calls']} calls)",
          f"- Tokens: {_v(tot['tokens']['value'])}",
          f"- Elapsed s: {_v(t['elapsed_s']['value'])}; active s: {_v(t['active_s']['value'])}; "
          f"waiting for a decision s: {_v(t['waiting_for_decision_s']['value'])}",
          f"- Sum of reported call durations s: {_v(t['agent_time_sum_s']['value'])}", ""]
    for role, u in doc["usage"]["by_role"].items():
        L.append(f"- {role}: {u['calls']} calls, cost USD {_v(u['cost_usd']['value'])}")
    L.append("")

    # --- limits and reproduction ---------------------------------------------------------------------
    L += ["## Limits", "",
          "- Derived only from the state DB and frozen run artifacts; nothing is estimated.",
          "- A finding's handling is the lead's recorded response; \"not re-reported\" by the next review is a "
          "heuristic, not a human label.",
          "- Cost and tokens are provider-reported values; \"not reported\" means the CLI returned none.",
          f"- Adapter label: {_v(doc['labels'].get('result'))}"
          + (" — fake calls are not evidence of real model behaviour." if doc["labels"].get("fake_calls") else ""),
          "- Rates (first pass, rework, review effect) are in metrics.json.", "",
          "## Reproduce", "", "```",
          f"{reviews.FLOW} status {run_id}", f"{reviews.FLOW} reviews {run_id}",
          f"{reviews.FLOW} watch {run_id} --once",
          f"{reviews.FLOW} metrics {run_id}   # regenerates metrics.json and result.md; no model call",
          f"{reviews.FLOW} drive {run_id}     # continues a non-terminal run (may call models)"]
    if final is not None:
        L.append(f"git show {final['candidate_sha']}")
    L += ["```", ""]
    return "\n".join(L)
