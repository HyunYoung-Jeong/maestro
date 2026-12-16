"""`maestro` CLI: new, attach-request, attach-answer, submit, status.

Every command prints one JSON object on stdout. Failures print {"ok": false, "error": ...}
and exit 1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from pathlib import Path

from . import MaestroError
from . import context as ctx
from . import model_registry as mr
from . import store
from .artifacts import pretty_json, replace_file, sha256, write_once
from .runs import ACTIVE, TERMINAL, transition
from .spec import validate_brief, validate_plan

RUN_ID_RE = re.compile(r"^r-[0-9a-f]{12}$")
Q_ID_RE = re.compile(r"^Q-[1-9][0-9]*$")
FLOW = "./dev/flow"


class Project:
    def __init__(self, cwd: Path):
        self.root = ctx.project_root(cwd)
        self.state_dir = self.root / ".maestro"
        self.conn = store.connect(self.state_dir)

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
    """Freeze a run artifact. Must run inside store.tx(): the SQLite record is authoritative,
    so an unrecorded file left by a failed attempt is replaced, a recorded one never is."""
    digest = sha256(data)
    recorded = store.artifact_sha(p.conn, run_id, rel)
    if recorded is not None:
        if recorded != digest:
            raise MaestroError(f"{rel} is already recorded with different content; it cannot be replaced",
                               code="artifact_conflict", path=rel, sha256=recorded)
        return digest, False
    replace_file(p.run_dir(run_id) / rel, data)
    store.record_artifact(p.conn, run_id, rel, digest)
    return digest, True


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
    files = {"context-v1.json": pretty_json(ctx.build_context(p.root, base_sha, run_id, 1, topic))}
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
    out = {"run_id": run_id, "state": "draft", "base_sha": base_sha, "project_id": project_id,
           "context_ref": "context-v1.json", "routing_draft": "routing-draft.json" in hashes}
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
    routing_bytes = pretty_json(mr.snapshot(models, run_id, plan))
    policy = mr.policy_hash(models)
    with store.tx(p.conn):
        if store.get_run(p.conn, run_id)["plan_version"] != run["plan_version"]:
            raise MaestroError("run changed concurrently; retry", code="version_conflict")
        hashes = {name: _freeze(p, run_id, name, data)[0] for name, data in
                  ((brief_name, brief_bytes), (plan_name, plan_bytes), (routing_name, routing_bytes))}
        p.conn.execute(
            "INSERT INTO submissions VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, pv, bv, hashes[brief_name], hashes[plan_name], hashes[routing_name],
             policy, brief["context_ref"], store.now()))
        seq = store.apply_transition(
            p.conn, run_id, event,
            {"brief_version": bv, "plan_version": pv, "context_ref": brief["context_ref"],
             "policy_hash": policy, "artifacts": hashes},
            brief_version=bv, plan_version=pv)
    return {"run_id": run_id, "state": "specified", "brief_version": bv, "plan_version": pv,
            "routing_ref": routing_name, "policy_hash": policy, "event_seq": seq, "idempotent": False}


def status(p: Project, run_id: str) -> dict:
    run = p.run(run_id)
    has_request = store.artifact_sha(p.conn, run_id, "request.md") is not None
    next_command = None
    if run["state"] == "draft":
        next_command = (f"{FLOW} submit {run_id} --brief FILE --plan FILE" if has_request
                        else f"{FLOW} attach-request {run_id} --file <path|->")
    artifacts = {r["path"]: r["sha256"] for r in p.conn.execute(
        "SELECT path, sha256 FROM artifacts WHERE run_id=? ORDER BY path", (run_id,))}
    return {"run_id": run_id, "state": run["state"], "resume_state": run["resume_state"],
            "topic": run["topic"], "base_sha": run["base_sha"],
            "context_version": run["context_version"], "brief_version": run["brief_version"],
            "plan_version": run["plan_version"], "request_attached": has_request,
            "last_event_seq": store.last_seq(p.conn, run_id), "next_command": next_command,
            "artifacts": artifacts}


def _read_input(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    try:
        return Path(path).read_bytes()
    except OSError as e:
        raise MaestroError(f"cannot read {path!r}: {e}", code="invalid_input") from None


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
    s = sub.add_parser("status")
    s.add_argument("run_id")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        p = Project(Path.cwd())
        if args.cmd == "new":
            out = new(p, args.topic, _read_input(args.request) if args.request else None)
        elif args.cmd == "attach-request":
            out = attach_request(p, args.run_id, _read_input(args.file))
        elif args.cmd == "attach-answer":
            out = attach_answer(p, args.run_id, args.question, _read_input(args.file))
        elif args.cmd == "submit":
            out = submit(p, args.run_id, args.brief, args.plan)
        else:
            out = status(p, args.run_id)
    except MaestroError as e:
        print(json.dumps({"ok": False, "error": {"code": e.code, "message": str(e), **e.details}},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **out}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
