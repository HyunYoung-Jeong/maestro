"""`maestro` CLI (`./dev/flow`): new, attach-request, attach-answer, submit, status, plan, models,
context, memory, ready, review, reviews, respond, decide, resume, ask, questions, report, watch,
cancel, start, data, doctor, demo, drive, metrics, slack serve, and the hidden `_run-job`.

Every command prints one JSON object on stdout, except `watch` (one line per event), `tail`,
`status --watch` (text for a person) and `slack serve` (one JSON status line per pass). Failures
print {"ok": false, "error": ...} and exit 1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path

from . import MaestroError
from . import context as ctx
from . import data as data_registry
from . import decisions
from . import memory_bridge
from . import model_registry as mr
from . import integration, questions, reporting, review_routing, reviews, slack_bridge, specialists, store, workspace
from . import context_routing
from .artifacts import pretty_json, sha256, write_once
from .runs import ACTIVE, TERMINAL, transition
from .spec import open_questions as spec_open_questions, validate_brief, validate_plan

RUN_ID_RE = re.compile(r"^r-[0-9a-f]{12}$")
Q_ID_RE = re.compile(r"^Q-[1-9][0-9]*$")
FLOW = "./dev/flow"


class Project:
    def __init__(self, cwd: Path, view: bool = False):
        """`view`: only look (a read-only connection; a project without state stays without)."""
        self.root = ctx.project_root(cwd)
        self.state_dir = self.root / ".maestro"
        self.conn = (store.connect_readonly if view else store.connect)(self.state_dir)

    def project_id(self) -> str:
        path = self.state_dir / "project.json"
        if not path.exists():
            doc = {"schema_version": 1, "project_id": str(uuid.uuid4())}
            try:
                write_once(path, pretty_json(doc))
            except MaestroError:
                pass  # another process created it first
        return json.loads(path.read_bytes())["project_id"]

    def run_dir(self, run_id: str) -> Path:
        if not RUN_ID_RE.match(run_id):
            raise MaestroError(f"invalid run id {run_id!r}", code="unknown_run", run_id=run_id)
        return self.state_dir / "runs" / run_id

    def run(self, run_id: str):
        self.run_dir(run_id)
        return store.get_run(self.conn, run_id)

    def recorded(self, run_id: str):
        return lambda path: store.artifact_sha(self.conn, run_id, path)


def _freeze(p: Project, run_id: str, rel: str, data: bytes) -> tuple[str, bool]:
    """Must run inside store.tx(); see store.freeze."""
    return store.freeze(p.conn, run_id, p.run_dir(run_id), rel, data)


def _attach(p: Project, run_id: str, rel: str, data: bytes, event: str, extra: dict) -> dict:
    run = p.run(run_id)
    if run["state"] in TERMINAL:
        raise MaestroError(f"run is {run['state']}", code="run_closed")
    if not data:
        raise MaestroError(f"{rel}: empty input", code="empty_input")
    with store.tx(p.conn):  # check + write + record + event under one write lock
        digest, created = _freeze(p, run_id, rel, data)
        if created:
            store.append_event(p.conn, run_id, event, {"path": rel, "sha256": digest, **extra})
    return {"run_id": run_id, "path": rel, "sha256": digest, "created": created}


def attach_request(p: Project, run_id: str, data: bytes) -> dict:
    return _attach(p, run_id, "request.md", data, "request_attached", {})


def attach_answer(p: Project, run_id: str, question: str, data: bytes) -> dict:
    if not Q_ID_RE.match(question):
        raise MaestroError(f"invalid question id {question!r} (expected Q-<n>)", code="invalid_question")
    return _attach(p, run_id, f"answers/{question}.md", data, "answer_attached", {"question": question})


def new(p: Project, topic: str | None, request: bytes | None) -> dict:
    project_id = p.project_id()
    base_sha = ctx.resolve_base(p.root)
    run_id = "r-" + uuid.uuid4().hex[:12]
    run_dir = p.run_dir(run_id)
    extra = ctx.extra_dirs(reviews.config(p.root))
    files = {"context-v1.json": pretty_json(ctx.build_context(p.root, base_sha, run_id, 1, topic, extra))}
    # Initial policy snapshot at draft time (spec §2.3); submit fixes routing-vN.json.
    try:
        files["routing-draft.json"] = pretty_json(mr.snapshot(mr.load_models(p.root), run_id))
    except MaestroError as e:
        if e.code != "models_missing":
            raise
    ts = store.now()
    with store.tx(p.conn):
        p.conn.execute(
            "INSERT INTO runs (run_id, project_id, state, topic, base_sha, context_version,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (run_id, project_id, "draft", topic, base_sha, 1, ts, ts))
        hashes = {name: _freeze(p, run_id, name, data)[0] for name, data in files.items()}
        store.append_event(p.conn, run_id, "run_created",
                           {"base_sha": base_sha, "topic": topic, "artifacts": hashes},
                           None, "draft")
    snap = memory_bridge.take_snapshot(p.conn, p.root, run_id)
    out = {"run_id": run_id, "state": "draft", "base_sha": base_sha, "project_id": project_id,
           "context_ref": "context-v1.json", "routing_draft": "routing-draft.json" in hashes,
           "memory_snapshot": {"path": "memory-snapshot-v1.json", "status": snap["status"]}}
    if request is not None:
        out["request"] = attach_request(p, run_id, request)
    return out


def _load_json(path: str, kind: str):
    try:
        return json.loads(Path(path).read_bytes())
    except (OSError, ValueError) as e:
        raise MaestroError(f"cannot read {kind} {path!r}: {e}", code="invalid_input") from None


def submit(p: Project, run_id: str, brief_file: str, plan_file: str | None) -> dict:
    run = p.run(run_id)
    request_sha = store.artifact_sha(p.conn, run_id, "request.md")
    if request_sha is None:
        raise MaestroError("request.md is not attached; the run stays draft",
                           code="request_missing",
                           next_command=f"{FLOW} attach-request {run_id} --file <path|->")
    request_path = p.run_dir(run_id) / "request.md"
    if not request_path.is_file() or sha256(request_path.read_bytes()) != request_sha:
        raise MaestroError("request.md does not match its recorded sha256", code="request_tampered")
    if plan_file is None:
        raise MaestroError("plan required: automatic assignment is not available yet; pass --plan FILE",
                           code="plan_required")
    run_dir = p.run_dir(run_id)
    brief = validate_brief(_load_json(brief_file, "brief"), run_id, run_dir, p.recorded(run_id))
    plan = validate_plan(_load_json(plan_file, "plan"), brief, mr.registered_checks(p.root))
    open_qs = spec_open_questions(brief, plan)  # unknown task ids refuse the submit before anything is written
    bv, pv = brief["brief_version"], plan["plan_version"]
    brief_bytes, plan_bytes = pretty_json(brief), pretty_json(plan)
    brief_name, plan_name, routing_name = f"brief-v{bv}.json", f"plan-v{pv}.json", plan["routing_ref"]

    prior = p.conn.execute("SELECT * FROM submissions WHERE run_id=? AND plan_version=?",
                           (run_id, pv)).fetchone()
    if prior is not None:
        if (prior["brief_version"], prior["brief_sha256"], prior["plan_sha256"]) != \
                (bv, sha256(brief_bytes), sha256(plan_bytes)):
            raise MaestroError(f"plan_version {pv} was already submitted with different content",
                               code="version_conflict")
        return {"run_id": run_id, "state": run["state"], "brief_version": bv, "plan_version": pv,
                "routing_ref": routing_name, "policy_hash": prior["policy_hash"], "idempotent": True}

    cur_bv, cur_pv = run["brief_version"] or 0, run["plan_version"] or 0
    if bv not in (cur_bv, cur_bv + 1) or bv < 1:
        raise MaestroError(f"brief_version must be {max(cur_bv, 1)} or {cur_bv + 1}", code="version_conflict")
    if pv != cur_pv + 1:
        raise MaestroError(f"plan_version must be {cur_pv + 1}", code="version_conflict")
    event = "spec_confirmed" if run["state"] == "draft" else "spec_or_plan_changed"
    transition(run["state"], event, run["resume_state"])  # reject before writing anything

    models = mr.load_models(p.root)
    routing = mr.snapshot(models, run_id, plan)
    # The adapters mode is pinned once per run (first submit); a later plan keeps it (ADR-0006).
    routing["adapters_mode"] = (reviews.run_mode(p.conn, p.root, run) if run["plan_version"]
                                else reviews.adapter_mode(p.root))
    routing["review_isolation"] = reviews.review_isolation(p.root)  # "packet_only" only if set explicitly
    routing["preapproved_fallbacks"] = reviews.preapproved_fallbacks(p.root)
    routing_bytes = pretty_json(routing)
    review_policy = review_routing.snapshot(p.root, plan)  # refuses a plan weaker than the policy
    review_policy_bytes = pretty_json(review_policy)
    # the data its checks read, by hash (ADR-0025); no file at all when no check uses data
    data_snap = data_registry.snapshot(p.root, plan, reviews.config(p.root).get("checks", {}), run["base_sha"])
    data_files = ((f"data-v{pv}.json", pretty_json(data_snap)),) if data_snap else ()
    policy = mr.policy_hash(models)
    with store.tx(p.conn):
        if store.get_run(p.conn, run_id)["plan_version"] != run["plan_version"]:
            raise MaestroError("run changed concurrently; retry", code="version_conflict")
        hashes = {name: _freeze(p, run_id, name, data)[0] for name, data in
                  ((brief_name, brief_bytes), (plan_name, plan_bytes), (routing_name, routing_bytes),
                   (plan["review_policy_ref"], review_policy_bytes), *data_files)}
        questions.supersede_old(p.conn, run_id, bv, pv)  # old-version questions stop blocking
        p.conn.execute(
            "INSERT INTO submissions VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, pv, bv, hashes[brief_name], hashes[plan_name], hashes[routing_name],
             policy, brief["context_ref"], store.now()))
        seq = store.apply_transition(
            p.conn, run_id, event,
            {"brief_version": bv, "plan_version": pv, "context_ref": brief["context_ref"],
             "policy_hash": policy, "artifacts": hashes,
             "review_policy": {k: review_policy[k] for k in ("source", "source_sha256", "policy_hash",
                                                              "task_classes")}},
            brief_version=bv, plan_version=pv)
    registered = questions.register_open_questions(p.root, p.conn, run_id, open_qs)
    return {"run_id": run_id, "state": store.get_run(p.conn, run_id)["state"], "brief_version": bv,
            "plan_version": pv, "routing_ref": routing_name, "policy_hash": policy, "event_seq": seq,
            "open_questions": registered, "idempotent": False}


def status(p: Project, run_id: str) -> dict:
    p.run(run_id)
    reviews.reconcile(p.conn, run_id)  # a dead review worker shows as interrupted, never as done
    run = p.run(run_id)
    has_request = store.artifact_sha(p.conn, run_id, "request.md") is not None
    if run["state"] == "draft":
        next_command = (f"{FLOW} submit {run_id} --brief FILE --plan FILE" if has_request
                        else f"{FLOW} attach-request {run_id} --file <path|->")
    else:
        next_command = reviews.next_command(p.conn, run_id)
    jobs = reviews.round_jobs(p.conn, run_id, run["plan_version"]) if run["plan_version"] else []
    artifacts = {r["path"]: r["sha256"] for r in p.conn.execute(
        "SELECT path, sha256 FROM artifacts WHERE run_id=? ORDER BY path", (run_id,))}
    return {"run_id": run_id, "state": run["state"], "resume_state": run["resume_state"],
            "topic": run["topic"], "base_sha": run["base_sha"],
            "context_version": run["context_version"], "brief_version": run["brief_version"],
            "plan_version": run["plan_version"], "request_attached": has_request,
            "last_event_seq": store.last_seq(p.conn, run_id), "next_command": next_command,
            "runtime": store.runtime_origin(),
            "review_jobs": [{k: j[k] for k in ("job_id", "round", "state", "review_slot_id", "result_ref")}
                            for j in jobs],
            "open_questions": [{k: q[k] for k in ("question_id", "state", "route", "slack_ts")} for q in
                               p.conn.execute("SELECT * FROM questions WHERE run_id=? AND state IN ('open','held')"
                                              " ORDER BY n", (run_id,))],
            "waiting_tasks": questions.blocked_tasks(p.conn, run_id),
            "parallel": integration.status(p.conn, p.root, run),
            "artifacts": artifacts}


def _read_input(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    try:
        return Path(path).read_bytes()
    except OSError as e:
        raise MaestroError(f"cannot read {path!r}: {e}", code="invalid_input") from None


def _json_input(path: str, kind: str):
    try:
        return json.loads(_read_input(path))
    except ValueError as e:
        raise MaestroError(f"{kind} is not valid JSON: {e}", code="invalid_input") from None


def plan_cmd(p: Project, run_id: str) -> dict:
    run = p.run(run_id)
    plan = reviews.plan_of(p.conn, p.root, run)
    sub = p.conn.execute("SELECT * FROM submissions WHERE run_id=? AND plan_version=?",
                         (run_id, run["plan_version"])).fetchone()
    return {"run_id": run_id, "state": run["state"], "brief_version": run["brief_version"],
            "plan_version": run["plan_version"], "mode": plan["mode"], "reason": plan["reason"],
            "tasks": [{k: t[k] for k in ("task_id", "owner", "reviewer", "controller", "owned_paths")}
                      for t in plan["tasks"]],
            "review_slots": plan["review_slots"], "integration": plan["integration"], "budget": plan["budget"],
            "specialist_jobs": plan["specialist_jobs"], "routing_ref": plan["routing_ref"],
            "policy_hash": sub["policy_hash"] if sub else None}


def models_cmd(p: Project, run_id: str | None) -> dict:
    if run_id is None:
        doc = mr.load_models(p.root)
        return {"source": str(mr.MODELS_PATH), "policy_hash": mr.policy_hash(doc),
                "roles": mr.resolve_roles(doc), "adapters_mode": reviews.adapter_mode(p.root)}
    run = p.run(run_id)
    if run["plan_version"] is None:
        raise MaestroError("the run has no frozen routing yet (submit first)", code="no_plan")
    routing = reviews._frozen_json(p.conn, p.root, run_id, f"routing-v{run['plan_version']}.json")
    inv = [{**{k: r[k] for k in ("job_id", "attempt_id", "method", "role", "adapter", "created_at")},
            "ok": None if r["ok"] is None else bool(r["ok"]),
            **({k: json.loads(r["result"]).get(k) for k in ("requested_model", "requested_effort",
                                                              "observed_model", "observed_effort", "failure",
                                                              "duration_s")} if r["result"] else {})}
           for r in p.conn.execute("SELECT * FROM invocations WHERE run_id=? ORDER BY id", (run_id,))]
    return {"run_id": run_id, "routing_ref": f"routing-v{run['plan_version']}.json",
            "policy_hash": routing["policy_hash"], "roles": routing["roles"],
            "plan_roles": routing.get("plan_roles"), "adapters_mode": routing.get("adapters_mode"),
            "invocations": inv}


def context_cmd(p: Project, args) -> dict:
    target = args.target
    if target[0] == "request":
        if len(target) != 2 or not args.file:
            raise MaestroError("usage: context request ID --task TASK --file FILE", code="invalid_input")
        run_id = target[1]
        run = p.run(run_id)
        req = _json_input(args.file, "context request")
        if not isinstance(req, dict):
            raise MaestroError("context request must be a JSON object", code="invalid_request")
        req.setdefault("task_id", args.task)
        if req["task_id"] != args.task:  # one task decides the check, the destination and the memory role
            raise MaestroError(f"request task_id {req['task_id']!r} differs from --task {args.task!r}",
                               code="invalid_request")
        plan = reviews.plan_of(p.conn, p.root, run)
        task = next((t for t in plan["tasks"] if t["task_id"] == args.task), None)
        if task is None:
            raise MaestroError(f"task {args.task!r} is not in the plan", code="unknown_task")
        slot = next((s for s in plan["review_slots"] if s["slot_id"] == req.get("slot_id")), None)
        dest = slot["reviewer"] if req.get("requester_role") == "reviewer" and slot else task["owner"]
        mem = None  # memory is retrieved (and a grant issued) only for a request that will be accepted (F-14)
        if req.get("level") in ("L2", "L3") and \
                context_routing.validate(p.conn, p.root, run_id, req)["status"] == "accepted":
            mem = reviews._memory(p.conn, p.root, run, role=f"{dest}_{req['requester_role']}", level=req["level"],
                                  destination=dest, task_id=args.task, job_id=str(req.get("job_id")),
                                  query=str(req.get("purpose", "")))
        out = context_routing.handle(p.conn, p.root, run_id, req, destination=dest, memory=mem)
        if out["packet"]:
            pk = out["packet"]
            out["packet"] = {k: pk.get(k) for k in ("packet_id", "status", "code", "level", "missing")}
        return out
    if len(target) != 1 or not args.task:
        raise MaestroError("usage: context ID --task TASK", code="invalid_input")
    return reviews.start_task(p.root, p.conn, target[0], args.task)


def memory_cmd(p: Project, action: str, run_id: str, file: str | None) -> dict:
    run = p.run(run_id)
    if action == "status":
        snap = memory_bridge.take_snapshot(p.conn, p.root, run_id)
        policy = memory_bridge.load_policy(p.root)
        counts = {r[0]: r[1] for r in p.conn.execute(
            "SELECT state, COUNT(*) FROM memory_outbox WHERE project_id=? GROUP BY state", (run["project_id"],))}
        return {"run_id": run_id, "provider": policy["provider"], "api": "memory-interface v1",
                "snapshot": {k: snap.get(k) for k in ("status", "provider_id", "base_sha", "fallback_reason",
                                                      "approved_local_revision")},
                "snapshot_id": (snap.get("snapshot") or {}).get("snapshot_id"),
                "policy_hash": memory_bridge.policy_hash(policy), "proposals": counts}
    if action == "proposals":
        rows = p.conn.execute("SELECT key, state, attempts, last_error, created_at FROM memory_outbox"
                              " WHERE run_id=? ORDER BY created_at, key", (run_id,)).fetchall()
        return {"run_id": run_id, "proposals": [dict(r) for r in rows]}
    if not file:
        raise MaestroError("memory propose needs --file", code="invalid_input")
    return {"run_id": run_id, **memory_bridge.propose(p.conn, p.root, run_id, _json_input(file, "proposal"))}


def ready(p: Project, run_id: str, task_id: str) -> dict:
    run = p.run(run_id)
    if run["plan_version"] is not None and reviews.plan_of(p.conn, p.root, run)["mode"] == "parallel":
        return integration.ready(p.root, p.conn, run_id, task_id)
    if run["state"] != "implementing":
        raise MaestroError(f"ready needs an implementing run (state {run['state']})", code="invalid_state",
                           state=run["state"], next_command=reviews.next_command(p.conn, run_id))
    reviews.refuse_other_candidate(p.root, p.conn, run_id)
    plan = reviews.plan_of(p.conn, p.root, run)
    task = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
    if task is None:
        raise MaestroError(f"task {task_id!r} is not in the plan", code="unknown_task")
    wt = p.state_dir / "worktrees" / run_id / task_id
    if not wt.is_dir():
        raise MaestroError("the task has no worktree yet", code="no_worktree",
                           next_command=f"{FLOW} context {run_id} --task {task_id}")
    frozen = workspace.freeze_candidate(p.root, p.run_dir(run_id), run_id, task_id, run["base_sha"], wt,
                                        task["owned_paths"], plan_version=run["plan_version"])
    cand = frozen["candidate"]
    reviews.refuse_other_candidate(p.root, p.conn, run_id, cand)
    with store.tx(p.conn):
        cur = p.run(run_id)
        if (cur["state"], cur["plan_version"]) != ("implementing", run["plan_version"]):
            raise MaestroError("run changed concurrently; retry", code="version_conflict")
        if reviews.record_candidate(p.conn, run_id, run["plan_version"], task_id, run["base_sha"], frozen):
            store.append_event(p.conn, run_id, "candidate_ready",
                               {"task_id": task_id, "candidate_id": cand["candidate_id"],
                                "candidate_sha": cand["candidate_sha"]})
    return {"run_id": run_id, "state": run["state"], "task_id": task_id, "candidate_id": cand["candidate_id"],
            "candidate_sha": cand["candidate_sha"], "files": frozen["files"]}


def reviews_cmd(p: Project, run_id: str) -> dict:
    p.run(run_id)
    reviews.reconcile(p.conn, run_id)
    from . import metrics
    run = p.run(run_id)
    out = []
    calls_by_job = {}
    p.conn.execute("BEGIN")  # one read snapshot: jobs, call counts and costs agree
    try:
        for c in metrics._invocations(p.conn, run_id):
            calls_by_job.setdefault(c["job_id"], []).append(c)
        jobs = p.conn.execute("SELECT * FROM review_jobs WHERE run_id=? ORDER BY plan_version, round, review_slot_id",
                              (run_id,)).fetchall()
        counts = {j["job_id"]: p.conn.execute("SELECT COUNT(*), SUM(ok IS NULL) FROM invocations WHERE job_id=?",
                                              (j["job_id"],)).fetchone() for j in jobs}
    finally:
        p.conn.execute("ROLLBACK")  # read-only
    for j in jobs:
        job_plan = reviews._frozen_json(p.conn, p.root, run_id, f"plan-v{j['plan_version']}.json")
        latest = reviews.latest_candidate(p.conn, run_id, j["plan_version"], reviews.review_task(job_plan))
        calls = counts[j["job_id"]]
        resp = p.conn.execute("SELECT author, stale FROM responses WHERE job_id=?", (j["job_id"],)).fetchall()
        out.append({**reviews.job_view(j), "required": True,
                    "isolation": reviews.isolation_label(p.conn, p.root, run_id, j["plan_version"]),
                    "stale": j["plan_version"] != run["plan_version"] or latest is None
                    or latest["candidate_id"] != j["candidate_id"],
                    "invocations": calls[0], "unfinished_invocations": calls[1] or 0,
                    "responses": [dict(r) for r in resp],
                    "cost_usd": metrics._usage(calls_by_job.get(j["job_id"], []))["cost_usd"]})
    return {"run_id": run_id, "state": run["state"], "jobs": out}


def decide(p: Project, args) -> dict:
    run_id = args.run_id
    p.run(run_id)
    if args.retry_commit:
        rows = p.conn.execute("SELECT * FROM decisions WHERE run_id=? AND status!='committed'"
                              + (" AND decision_id=?" if args.decision else ""),
                              (run_id, args.decision) if args.decision else (run_id,)).fetchall()
        if not rows:
            raise MaestroError("no pending project decision to retry", code="no_pending_decision")
        if len(rows) > 1:
            raise MaestroError("several pending decisions; choose one with --decision ID",
                               code="ambiguous_decision", decisions=[r["decision_id"] for r in rows])
        row = rows[0]
        return _commit(p, run_id, row["decision_id"], row["branch"], row["content"], args.question)
    if not args.file:
        raise MaestroError("decide needs --file (or --retry-commit)", code="invalid_input")
    raw = _read_input(args.file)  # read once: stdin cannot be read twice
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise MaestroError(f"decision is not valid JSON: {e}", code="invalid_input") from None
    if args.question and args.scope == "run":  # the question box: same apply path as Slack answers
        if not Q_ID_RE.match(args.question):
            raise MaestroError(f"invalid question id {args.question!r}", code="invalid_question")
        return questions.apply_answer(p.root, p.conn, run_id, args.question, doc, source="terminal",
                                      answer_key=f"terminal:{args.question}:{sha256(raw)}",
                                      evidence={"source": "terminal", "verbatim": raw.decode("utf-8", "replace"),
                                                "sha256": sha256(raw)})
    if args.scope == "run":
        return reviews.decide_run(p.root, p.conn, run_id, doc, args.question)
    # project scope: the user confirmed the target branch by naming it (§3.1)
    if not args.branch:
        raise MaestroError("--scope project needs --branch BRANCH (the confirmed target branch)",
                           code="branch_required")
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) and doc[k].strip()
                                            for k in ("decision", "reason", "evidence")):
        raise MaestroError("project decision needs decision, reason and evidence strings", code="invalid_decision")
    scope, sup = doc.get("scope", "global"), doc.get("supersedes")
    render = lambda did: decisions.render(did, scope, doc["decision"], doc["reason"], doc["evidence"],
                                          supersedes=sup)
    with store.tx(p.conn):  # a retry of the same request reuses its ID
        did = next((r["decision_id"] for r in p.conn.execute(
            "SELECT decision_id, content FROM decisions WHERE run_id=? AND branch=?", (run_id, args.branch))
            if r["content"] == render(r["decision_id"])), None) or decisions.new_decision_id()
        decisions.record(p.conn, args.branch, render(did), run_id=run_id, decision_id=did)
    return _commit(p, run_id, did, args.branch, render(did), args.question)


def _commit(p: Project, run_id: str, did: str, branch: str, content: str, question: str | None) -> dict:
    """Commit a project decision; once it is committed (first time or on --retry-commit) it
    resolves the run the same way as a run-scope decision."""
    result = decisions.commit_decision(p.root, branch, did, content)
    with store.tx(p.conn):
        decisions.mark(p.conn, did, result)
        store.append_event(p.conn, run_id, "project_decision_commit",
                           {"decision_id": did, "branch": branch, **{k: v for k, v in result.items()}})
    if result["status"] != "decision_pending":
        reviews.decide_run(p.root, p.conn, run_id, {"decision": f"project decision {did}",
                                                    "project_decision": did}, question)
    out = {"run_id": run_id, "decision_id": did, "branch": branch, **result,
           "path": f"{decisions.DECISIONS_DIR}/{did}.md", "state": p.run(run_id)["state"]}
    if result["status"] == "decision_pending":
        out["next_command"] = f"{FLOW} decide {run_id} --retry-commit --decision {did}"
    return out


def cancel(p: Project, run_id: str) -> dict:
    """Any non-terminal state -> cancelled; open questions, pending resumes and unsent Slack items end."""
    with store.tx(p.conn):
        run = p.run(run_id)
        if run["state"] in TERMINAL:
            raise MaestroError(f"run is already {run['state']}", code="run_closed")
        store.apply_transition(p.conn, run_id, "cancel", {"by": "user"})
        out = questions.cancel_open(p.conn, run_id)
        out["outbox_cancelled"] = slack_bridge.cancel_run(p.conn, run_id)
    if killed := reviews.kill_detached(p.root, run_id):  # detached checks outlive a drive, not their run
        out["detached_checks_killed"] = killed
    return {"run_id": run_id, "state": "cancelled", **out}


def watch(p: Project, run_id: str, once: bool, after: int, poll_s: float = 1.0) -> int:
    """Print one line per event (append-only seq). Read-only: reconnecting changes no state."""
    import time
    p.run(run_id)
    while True:
        # state first, then events: anything committed before a terminal state is still printed
        terminal = p.run(run_id)["state"] in TERMINAL
        for e in p.conn.execute("SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, after)):
            after = e["seq"]
            move = f" {e['from_state']}->{e['to_state']}" if e["to_state"] else ""
            payload = {k: v for k, v in json.loads(e["payload"]).items() if k != "runtime"}
            print(f"{e['seq']} {e['ts']} {e['type']}{move} {questions.redact(json.dumps(payload, ensure_ascii=False))}",
                  flush=True)
        if once or terminal:
            return 0
        time.sleep(poll_s)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="maestro")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new")
    s.add_argument("--topic")
    s.add_argument("--request")
    s = sub.add_parser("attach-request")
    s.add_argument("run_id")
    s.add_argument("--file", required=True)
    s = sub.add_parser("attach-answer")
    s.add_argument("run_id")
    s.add_argument("--question", required=True)
    s.add_argument("--file", required=True)
    s = sub.add_parser("submit")
    s.add_argument("run_id")
    s.add_argument("--brief", required=True)
    s.add_argument("--plan")
    for name in ("status", "plan", "reviews"):
        s = sub.add_parser(name)
        s.add_argument("run_id")
        if name == "status":
            s.add_argument("--watch", action="store_true",
                           help="a short summary for a person, redrawn when it changes until the run ends (read-only)")
            s.add_argument("--once", action="store_true", help="with --watch: print the summary once")
    sub.add_parser("models").add_argument("run_id", nargs="?")
    s = sub.add_parser("context")
    s.add_argument("target", nargs="+", metavar="ID | request ID")
    s.add_argument("--task")
    s.add_argument("--file")
    s = sub.add_parser("memory")
    s.add_argument("action", choices=("status", "proposals", "propose"))
    s.add_argument("run_id")
    s.add_argument("--file")
    s = sub.add_parser("ready")
    s.add_argument("run_id")
    s.add_argument("--task", required=True)
    s = sub.add_parser("review")
    s.add_argument("run_id")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--job")
    s = sub.add_parser("respond")
    s.add_argument("run_id")
    s.add_argument("--file", required=True)
    s = sub.add_parser("decide")
    s.add_argument("run_id")
    s.add_argument("--file")
    s.add_argument("--scope", choices=("run", "project"), default="run")
    s.add_argument("--question")
    s.add_argument("--branch")
    s.add_argument("--retry-commit", action="store_true")
    s.add_argument("--decision")
    s = sub.add_parser("resume")
    s.add_argument("run_id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--restart", action="store_true")
    g.add_argument("--check", action="store_true")
    s = sub.add_parser("data", help="the data registry (orchestration/data.toml): each entry's current hash")
    s.add_argument("--hash", metavar="PATH", help="print the registry digest of a file or directory")
    sub.add_parser("doctor").add_argument("--auth", action="store_true",
                                          help="also check that agy is signed in (`agy usage`; no model call)")
    s = sub.add_parser("ask")
    s.add_argument("run_id")
    s.add_argument("--file", required=True)
    for name in ("questions", "report", "cancel"):
        sub.add_parser(name).add_argument("run_id")
    s = sub.add_parser("specialists")
    s.add_argument("run_id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--job")
    g.add_argument("--submit", metavar="FILE")
    g.add_argument("--gate", metavar="JOB")
    s = sub.add_parser("watch")
    s.add_argument("run_id")
    s.add_argument("--once", action="store_true")
    s.add_argument("--from-seq", type=int, default=0)
    s = sub.add_parser("tail", help="follow one provider's model calls in a run, live")
    s.add_argument("run_id")
    s.add_argument("--adapter", required=True, choices=("claude", "codex", "antigravity"))
    s.add_argument("--once", action="store_true")
    s = sub.add_parser("start")
    s.add_argument("--run")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--socket", help="tmux -L socket name (tests)")
    s.add_argument("--no-attach", action="store_true")
    s.add_argument("--studio", action="store_true",
                   help="the studio window: agy conductor, the claude and codex apps, a console (ADR-0014)")
    s.add_argument("--drive", metavar="RUN_ID", help="with --studio: run `drive RUN_ID` in the console pane")
    s = sub.add_parser("demo")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--fake", action="store_true")
    g.add_argument("--real", action="store_true")
    s.add_argument("--execution", choices=("claude_lead", "codex_lead", "parallel"), default="claude_lead")
    s.add_argument("--dir")
    s.add_argument("--interactive", action="store_true", help="with --real: leads run in the real apps (studio)")
    s.add_argument("--socket", help="tmux -L socket name (tests)")
    s = sub.add_parser("drive", help="run a submitted run headlessly on its pinned adapters until a stop")
    s.add_argument("run_id")
    s.add_argument("--max-rounds", type=int)
    s.add_argument("--retry-failed-lead", action="store_true",
                   help="allow one more attempt of each task's failed lead call (recorded as an event)")
    sub.add_parser("metrics", help="regenerate metrics.json and result.md (no model call); print metrics").add_argument("run_id")
    s = sub.add_parser("slack").add_subparsers(dest="slack_cmd", required=True).add_parser(
        "serve", help="Socket Mode bridge: receive, process, report, flush (JSON status lines; needs [slack] extra)")
    s.add_argument("--seconds", type=float, help="stop after N seconds")
    s.add_argument("--once", action="store_true", help="one pass over what is pending, then exit")
    s = sub.add_parser("autopilot", help="carry on runs after decisions with no terminal action: checkpoint "
                                         "questions for parked runs, one drive per run with a due continuation")
    s.add_argument("--seconds", type=float, help="keep ticking for N seconds (default: one tick)")
    s.add_argument("--every", type=float, default=5.0, help="seconds between ticks")
    s = sub.add_parser("_run-job")
    s.add_argument("run_id")
    s.add_argument("job_id")
    sub.add_parser("_autodrive").add_argument("run_id")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "demo":
            from .examples.demo import demo
            if not (args.fake or args.real):
                raise MaestroError("choose `demo --fake` or `demo --real`", code="fake_required")
            out = demo(args.execution, args.dir, real=args.real, interactive=args.interactive, socket=args.socket)
        elif args.cmd == "slack":  # like watch: one JSON line per pass
            p = Project(Path.cwd())
            return slack_bridge.serve_cli(p.root, p.conn, args.seconds, args.once)
        elif args.cmd == "watch":
            return watch(Project(Path.cwd(), view=True), args.run_id, args.once, args.from_seq)
        elif args.cmd == "status" and (args.watch or args.once):
            if not args.watch:
                raise MaestroError("--once needs --watch", code="invalid_input")
            from .live import follow_board
            p = Project(Path.cwd(), view=True)
            p.run(args.run_id)  # unknown run -> error
            follow_board(p.root, p.conn, args.run_id, args.once)
            return 0
        elif args.cmd == "tail":
            from .live import follow
            p = Project(Path.cwd(), view=True)
            p.run(args.run_id)  # unknown run -> error
            follow(reviews._run_dir(p.root, args.run_id), args.adapter,
                   lambda: p.run(args.run_id)["state"] in TERMINAL, out=lambda s: print(s, flush=True),
                   once=args.once)
            return 0
        elif args.cmd == "start":
            from .terminal import start, studio
            if args.drive and not args.studio:
                raise MaestroError("--drive needs --studio", code="invalid_input")
            if args.studio:
                if args.run or args.dry_run:
                    raise MaestroError("--studio takes no --run or --dry-run (use --drive RUN_ID)", code="invalid_input")
                out = studio(ctx.project_root(Path.cwd()), args.socket, False if args.no_attach else None, args.drive)
            else:
                out = start(ctx.project_root(Path.cwd()), args.run, args.socket, args.dry_run,
                            False if args.no_attach else None)
        elif args.cmd == "data":
            out = data_status(ctx.project_root(Path.cwd()), args.hash)
        elif args.cmd == "doctor":
            from .doctor import report
            out = report(Path.cwd(), args.auth)
        else:
            out = _dispatch(Project(Path.cwd()), args)
    except MaestroError as e:
        print(json.dumps({"ok": False, "error": {"code": e.code, "message": str(e), **e.details}},
                         ensure_ascii=False, default=str))
        return 1
    # a demo or drive that stops anywhere but `done` (needs_decision, an error) is not a success
    ok = args.cmd not in ("demo", "drive") or (out.get("final_state") or out.get("state")) == "done"
    print(json.dumps({"ok": ok, **out}, ensure_ascii=False, default=str))
    return 0 if ok else 2


def data_status(root: Path, path: str | None) -> dict:
    """`flow data`: each registered entry with its current digest; `--hash PATH`: one path's digest."""
    if path is not None:
        target = data_registry.resolve(Path.cwd(), path)
        return {"path": str(target), "sha256": data_registry.digest(target)}
    out = {}
    for did, e in data_registry.load(root).items():
        try:
            cur = data_registry.current(root, e)
        except MaestroError as err:
            cur = None
            e = {**e, "problem": str(err)}
        out[did] = {**e, "current": cur, "matches": cur == e["sha256"]}
    return {"data": out}


def _dispatch(p: Project, args) -> dict:
    c = args.cmd
    if c == "new":
        return new(p, args.topic, _read_input(args.request) if args.request else None)
    if c == "attach-request":
        return attach_request(p, args.run_id, _read_input(args.file))
    if c == "attach-answer":
        return attach_answer(p, args.run_id, args.question, _read_input(args.file))
    if c == "submit":
        return submit(p, args.run_id, args.brief, args.plan)
    if c == "status":
        return status(p, args.run_id)
    if c == "plan":
        return plan_cmd(p, args.run_id)
    if c == "models":
        return models_cmd(p, args.run_id)
    if c == "context":
        return context_cmd(p, args)
    if c == "memory":
        return memory_cmd(p, args.action, args.run_id, args.file)
    if c == "ready":
        return ready(p, args.run_id, args.task)
    if c == "reviews":
        return reviews_cmd(p, args.run_id)
    if c == "review":
        p.run(args.run_id)
        if args.wait:
            if not args.job:
                raise MaestroError("--wait needs --job JOB", code="invalid_input")
            return reviews.wait(p.root, p.conn, args.run_id, args.job)
        return reviews.request_review(p.root, p.conn, args.run_id)
    if c == "respond":
        p.run(args.run_id)
        return reviews.respond(p.root, p.conn, args.run_id, _json_input(args.file, "response"))
    if c == "decide":
        return decide(p, args)
    if c == "ask":
        p.run(args.run_id)
        return questions.ask(p.root, p.conn, args.run_id, _json_input(args.file, "question"))
    if c == "questions":
        p.run(args.run_id)
        return questions.listing(p.conn, args.run_id)
    if c == "report":  # on demand: never moves the periodic cursor
        p.run(args.run_id)
        s = reporting.summary(p.root, p.conn, args.run_id)
        return {**s, "text": reporting.render(s)}
    if c == "cancel":
        return cancel(p, args.run_id)
    if c == "specialists":
        p.run(args.run_id)
        if args.submit:
            return specialists.submit(p.root, p.conn, args.run_id, _json_input(args.submit, "specialist job"))
        if args.gate:
            return specialists.gate(p.root, p.conn, args.run_id, args.gate)
        return specialists.listing(p.root, p.conn, args.run_id, args.job)
    if c == "resume":
        p.run(args.run_id)
        return reviews.resume(p.root, p.conn, args.run_id, restart=args.restart, check=args.check)
    if c == "drive":
        from .drive import drive
        p.run(args.run_id)
        return drive(p.root, p.conn, args.run_id, args.max_rounds, args.retry_failed_lead)
    if c == "metrics":
        from . import metrics
        run = p.run(args.run_id)
        doc = metrics.compute(p.root, p.conn, args.run_id)
        written = run["state"] in metrics.WRITE_STATES
        return {"path": str(metrics.write(p.root, p.conn, args.run_id)) if written else None,
                "written": written, "metrics": doc}
    if c == "_run-job":
        p.run(args.run_id)
        return reviews.run_job(p.root, p.conn, args.run_id, args.job_id)
    if c == "autopilot":
        from . import autopilot
        end, ticks = time.monotonic() + (args.seconds or 0), []
        while True:
            ticks.append(autopilot.tick(p.root, p.conn))
            if time.monotonic() >= end:
                return {"ticks": len(ticks), "checkpoints": [q for t in ticks for q in t["checkpoints"]],
                        "drives": [r for t in ticks for r in t["drives"]]}
            time.sleep(args.every)
    if c == "_autodrive":
        from . import autopilot
        p.run(args.run_id)
        return autopilot.autodrive(p.root, p.conn, args.run_id)
    raise AssertionError(c)


if __name__ == "__main__":
    sys.exit(main())
