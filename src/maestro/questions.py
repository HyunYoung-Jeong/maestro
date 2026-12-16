"""Question box (spec 4.7, 4.4): `flow ask`, `flow questions`, `flow decide --question`.

Question state is tracked apart from run state. A question blocks only the tasks it names;
the run parks in `needs_decision` only when every plan task is blocked, a person must answer,
and no review job is still running. Terminal and Slack answers share ONE apply path
(`apply_answer`): validity checks, then one transaction recording the decision, the question
state and a unique resume row per (decision, task). `consume_resumes` turns resume rows into
`task_resumed` events exactly once per key, across restarts.

Routing (`route`): document | delegate | human | unclassified. The classifier is Neon through the
adapter layer: fake scenario only; a real-mode run records `unclassified` (real Neon is P8).
`resolution_source` (document | delegate | human) is set when a question is actually resolved.
A document answer is accepted only when every cited ref exists in the run's frozen brief or in a
committed, unsuperseded project decision; otherwise the question goes to a person.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from . import MaestroError
from . import reviews, store
from .artifacts import canonical_json, pretty_json, sha256
from .packets import SECRET_PATTERNS
from .runs import ACTIVE, TERMINAL

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
  run_id TEXT NOT NULL,
  question_id TEXT NOT NULL,
  n INTEGER NOT NULL,
  thread_key TEXT NOT NULL,           -- brief/plan version + scope + issue: one thread per key
  state TEXT NOT NULL CHECK (state IN ('open','held','answered','cancelled')),
  route TEXT NOT NULL,                -- document | delegate | human | unclassified
  route_detail TEXT,
  resolution_source TEXT,             -- document | delegate | human, once resolved
  askers TEXT NOT NULL,               -- json list
  owner_lead TEXT NOT NULL,
  task_id TEXT, finding_id TEXT, criterion TEXT,
  brief_version INTEGER NOT NULL,
  plan_version INTEGER NOT NULL,
  candidate_id TEXT,
  issue TEXT NOT NULL,
  text TEXT NOT NULL,
  blocks TEXT NOT NULL,               -- json [{task_id, resume_point}]
  classification TEXT,                -- json, as returned by the classifier
  options TEXT NOT NULL,              -- json [{id, label, aliases?, effect?, hold?}]
  option_version INTEGER NOT NULL DEFAULT 1,
  slack_ts TEXT,                      -- parent DM message, once posted
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (run_id, question_id),
  UNIQUE (run_id, n)
);
CREATE TABLE IF NOT EXISTS question_answers (   -- every answer attempt (audit, dedup by key)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  question_id TEXT NOT NULL,
  answer_key TEXT NOT NULL,
  source TEXT NOT NULL,               -- terminal | slack
  outcome TEXT NOT NULL,              -- applied | held | duplicate | stale | invalid
  result TEXT NOT NULL,
  evidence TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (run_id, answer_key)
);
CREATE TABLE IF NOT EXISTS question_decisions (  -- at most one per question
  run_id TEXT NOT NULL,
  question_id TEXT NOT NULL,
  decision_id TEXT NOT NULL,
  resolution_source TEXT NOT NULL,
  choice TEXT,
  path TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, question_id)
);
CREATE TABLE IF NOT EXISTS resumes (
  resume_key TEXT PRIMARY KEY,        -- <decision_id>:<task_id>
  run_id TEXT NOT NULL,
  question_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  resume_point TEXT,
  state TEXT NOT NULL CHECK (state IN ('pending','consumed','cancelled')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""

Q_RE = re.compile(r"^Q-([1-9][0-9]*)$")
OPEN = ("open", "held")
PERSON = ("human", "unclassified")       # routes only a person can answer
CLASSIFIER_ROLE = "chief_orchestrator"   # Neon


def redact(text: str) -> str:
    """Everything that leaves the runtime for a model or Slack goes through this."""
    for p in SECRET_PATTERNS:
        text = p.sub("[REDACTED]", text)
    return text


def _q(conn, run_id: str, question_id: str):
    row = conn.execute("SELECT * FROM questions WHERE run_id=? AND question_id=?", (run_id, question_id)).fetchone()
    if row is None:
        raise MaestroError(f"unknown question {question_id!r} for run {run_id}", code="unknown_question",
                           question_id=question_id)
    return row


def view(q) -> dict:
    out = {k: q[k] for k in ("question_id", "state", "route", "route_detail", "resolution_source", "owner_lead",
                             "task_id", "finding_id", "criterion", "brief_version", "plan_version",
                             "candidate_id", "issue", "text", "option_version", "slack_ts")}
    for k in ("askers", "blocks", "options", "classification"):
        out[k] = json.loads(q[k]) if q[k] else None
    return out


def blocked_tasks(conn, run_id: str) -> dict[str, list[str]]:
    """task_id -> open/held question ids that block it."""
    out: dict[str, list[str]] = {}
    for q in conn.execute("SELECT question_id, blocks FROM questions WHERE run_id=? AND state IN ('open','held')"
                          " ORDER BY n", (run_id,)):
        for b in json.loads(q["blocks"]):
            out.setdefault(b["task_id"], []).append(q["question_id"])
    return out


def plan_tasks_blocked(conn, root: Path, run) -> list[str]:
    if run["plan_version"] is None:
        return []
    blocked = blocked_tasks(conn, run["run_id"])
    return [t["task_id"] for t in reviews.plan_of(conn, root, run)["tasks"] if t["task_id"] in blocked]


# --- ask ------------------------------------------------------------------------------------------

def _validate_ask(doc) -> dict:
    if not isinstance(doc, dict):
        raise MaestroError("question file must be a JSON object", code="invalid_question")
    for k in ("asker", "issue", "text"):
        if not isinstance(doc.get(k), str) or not doc[k].strip():
            raise MaestroError(f"question needs a non-empty {k!r} string", code="invalid_question")
    blocks = doc.get("blocked_tasks")
    if not isinstance(blocks, list) or not blocks or not all(
            isinstance(b, dict) and isinstance(b.get("task_id"), str) and b["task_id"] for b in blocks):
        raise MaestroError("blocked_tasks must list {task_id, resume_point} objects", code="invalid_question")
    _check_options(doc.get("options") or [])
    return doc


def _check_options(options) -> None:
    if not isinstance(options, list) or not all(isinstance(o, dict) and isinstance(o.get("id"), str)
                                                and isinstance(o.get("label"), str) for o in options):
        raise MaestroError("options must be [{id, label, aliases?, effect?, hold?}]", code="invalid_question")
    for o in options:
        for k, v in (o.get("effect") or {}).items():
            if k not in ("extra_review_rounds", "extra_real_calls") or isinstance(v, bool) or not isinstance(v, int) \
                    or v < 0:
                raise MaestroError(f"option {o['id']}: effect {k!r} is not allowed", code="invalid_question")


def _next_n(conn, root: Path, run) -> int:
    """Q numbers never collide with the brief's clarification ids or attached answers (spec 4.1)."""
    used = [r[0] for r in conn.execute("SELECT n FROM questions WHERE run_id=?", (run["run_id"],))]
    brief = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
    used += [int(m.group(1)) for c in brief.get("clarifications", []) if (m := Q_RE.match(c.get("id", "")))]
    used += [int(m.group(1)) for (p,) in conn.execute("SELECT path FROM artifacts WHERE run_id=? AND path LIKE"
                                                      " 'answers/Q-%'", (run["run_id"],))
             if (m := Q_RE.match(Path(p).stem))]
    return max(used, default=0) + 1


def ask(root: Path, conn, run_id: str, doc) -> dict:
    doc = _validate_ask(doc)
    run = store.get_run(conn, run_id)
    if run["state"] in TERMINAL or run["plan_version"] is None:
        raise MaestroError(f"questions need an active, submitted run (state {run['state']})", code="invalid_state")
    plan = reviews.plan_of(conn, root, run)
    task_id = doc.get("task_id") or doc["blocked_tasks"][0]["task_id"]
    task = next((t for t in plan["tasks"] if t["task_id"] == task_id), plan["tasks"][0])
    owner = doc.get("owner_lead") or f"{task['owner']}_lead"
    cand = reviews.latest_candidate(conn, run_id, run["plan_version"], task["task_id"])
    scope = doc.get("scope") or task_id
    thread_key = sha256(canonical_json([run["brief_version"], run["plan_version"], scope, doc["issue"].strip()]))
    blocks = [{"task_id": b["task_id"], "resume_point": b.get("resume_point")} for b in doc["blocked_tasks"]]
    with store.tx(conn):
        same = conn.execute("SELECT * FROM questions WHERE run_id=? AND thread_key=? ORDER BY n DESC LIMIT 1",
                            (run_id, thread_key)).fetchone()
        if same is not None and same["state"] in OPEN + ("answered",):
            # one thread: keep every asker and every affected task
            askers = json.loads(same["askers"])
            old = json.loads(same["blocks"])
            new_blocks = [b for b in blocks if b["task_id"] not in {o["task_id"] for o in old}]
            if doc["asker"] not in askers:
                askers.append(doc["asker"])
            if same["state"] in OPEN:
                old += new_blocks
            conn.execute("UPDATE questions SET askers=?, blocks=?, updated_at=? WHERE run_id=? AND question_id=?",
                         (json.dumps(askers), json.dumps(old), store.now(), run_id, same["question_id"]))
            store.append_event(conn, run_id, "question_merged",
                               {"question_id": same["question_id"], "asker": doc["asker"],
                                "tasks": [b["task_id"] for b in blocks]})
            if same["state"] == "answered":  # already decided: the new asker's tasks just get the answer
                did = conn.execute("SELECT decision_id FROM question_decisions WHERE run_id=? AND question_id=?",
                                   (run_id, same["question_id"])).fetchone()[0]
                _add_resumes(conn, run_id, same["question_id"], did, new_blocks)
            qid, merged = same["question_id"], True
        else:
            n = _next_n(conn, root, run)
            qid, merged = f"Q-{n}", False
            ts = store.now()
            conn.execute("INSERT INTO questions (run_id, question_id, n, thread_key, state, route, askers, owner_lead,"
                         " task_id, finding_id, criterion, brief_version, plan_version, candidate_id, issue, text,"
                         " blocks, options, created_at, updated_at) VALUES (?,?,?,?, 'open','unclassified',"
                         " ?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, qid, n, thread_key, json.dumps([doc["asker"]]), owner, task_id,
                          doc.get("finding_id"), doc.get("criterion"), run["brief_version"], run["plan_version"],
                          cand["candidate_id"] if cand else None, doc["issue"].strip(), doc["text"], json.dumps(blocks),
                          json.dumps(doc.get("options") or []), ts, ts))
            store.append_event(conn, run_id, "question_registered",
                               {"question_id": qid, "asker": doc["asker"], "owner_lead": owner,
                                "tasks": [b["task_id"] for b in blocks]})
    if not merged:
        _classify(root, conn, run_id, qid)
    consume_resumes(root, conn, run_id)
    with store.tx(conn):
        park_if_idle(root, conn, run_id)
    return {"run_id": run_id, "merged": merged, **view(_q(conn, run_id, qid)),
            "run_state": store.get_run(conn, run_id)["state"]}


# --- classification -------------------------------------------------------------------------------

def _classify(root: Path, conn, run_id: str, qid: str) -> None:
    run = store.get_run(conn, run_id)
    q = _q(conn, run_id, qid)
    if reviews.run_mode(conn, root, run) == "real":
        cls, route, detail = None, "unclassified", "unconfigured: real Neon classification is not implemented (P8)"
    else:
        cls = _call_classifier(root, conn, run, q)
        route, detail = _verify(conn, root, run, cls) if cls is not None else ("unclassified", "classifier failed")
    with store.tx(conn):
        q = _q(conn, run_id, qid)
        if q["state"] != "open":
            return
        options = (cls or {}).get("options")
        if options is not None:
            _check_options(options)
        conn.execute("UPDATE questions SET route=?, route_detail=?, classification=?, options=COALESCE(?, options),"
                     " updated_at=? WHERE run_id=? AND question_id=?",
                     (route, detail, json.dumps(cls) if cls is not None else None,
                      json.dumps(options) if options is not None else None, store.now(), run_id, qid))
        store.append_event(conn, run_id, "question_classified", {"question_id": qid, "route": route, "detail": detail})
        if route == "document":
            _record_decision(root, conn, run_id, _q(conn, run_id, qid), "document", None,
                             {"conclusion": cls.get("answer"), "refs": cls["refs"]})
        elif route == "delegate":
            store.append_event(conn, run_id, "question_delegated", {"question_id": qid, "owner_lead": q["owner_lead"],
                                                                     "refs": cls.get("refs")})
        else:
            store.append_event(conn, run_id, "decision_requested", {"question_id": qid, "route": route})


def _call_classifier(root: Path, conn, run, q) -> dict | None:
    """Neon through the adapter layer (fake only). The prompt is redacted model input."""
    prompt = redact(json.dumps({k: q[k] for k in ("question_id", "issue", "text", "task_id", "criterion",
                                                  "brief_version", "plan_version")}, ensure_ascii=False))
    cfg = reviews.role_cfg(conn, root, run, CLASSIFIER_ROLE)
    job_id = f"classify-{q['question_id']}-{uuid.uuid4().hex[:6]}"
    inv_id, attempt_id, n = reviews._start_invocation(conn, run["run_id"], job_id, "classify", CLASSIFIER_ROLE, "fake")
    cwd = reviews._run_dir(root, run["run_id"])
    res = reviews._invoke(root, "fake", cfg, "classify", n, job_id, attempt_id, cwd,
                          lambda a: a.classify(cwd, cfg, prompt=prompt, job_id=job_id, attempt_id=attempt_id))
    with store.tx(conn):
        reviews._finish_invocation(conn, inv_id, res)
    return res.payload if res.ok and isinstance(res.payload, dict) else None


def _verify(conn, root: Path, run, cls: dict) -> tuple[str, str | None]:
    """The runtime, not the classifier, decides whether a document/delegate route stands."""
    route = cls.get("route")
    if route not in ("document", "delegate"):
        return "human", cls.get("reason")
    refs = cls.get("refs") or []
    if not refs:
        return "human", f"{route} route rejected: uncited"
    if cls.get("conflict"):
        return "human", f"{route} route rejected: conflicting documents"
    for ref in refs:
        problem = _ref_problem(conn, root, run, ref)
        if problem:
            return "human", f"{route} route rejected: {problem}"
    if route == "delegate" and not any(r.get("kind") == "brief" and str(r.get("section", "")).startswith(
            "delegated_decisions") for r in refs):
        return "human", "delegate route rejected: no delegated_decisions basis"
    return route, None


def _ref_problem(conn, root: Path, run, ref) -> str | None:
    if not isinstance(ref, dict):
        return "malformed ref"
    if ref.get("kind") == "brief":
        if ref.get("version") != run["brief_version"]:
            return f"brief v{ref.get('version')} is superseded (current v{run['brief_version']})"
        node = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
        for part in str(ref.get("section", "")).split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            elif isinstance(node, list) and any(isinstance(x, dict) and x.get("id") == part for x in node):
                node = next(x for x in node if isinstance(x, dict) and x.get("id") == part)
            else:
                return f"brief section {ref.get('section')!r} not found"
        return None
    if ref.get("kind") == "decision":
        row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (ref.get("id"),)).fetchone()
        if row is None or row["status"] != "committed":
            return f"decision {ref.get('id')!r} is not a committed decision"
        if conn.execute("SELECT 1 FROM decisions WHERE supersedes=?", (row["decision_id"],)).fetchone() \
                or "- status: active" not in row["content"]:
            return f"decision {row['decision_id']} is superseded"
        if ref.get("sha256") and ref["sha256"] != row["content_sha256"]:
            return f"decision {row['decision_id']} version does not match"
        if f"## {ref.get('section')}\n" not in row["content"]:
            return f"decision section {ref.get('section')!r} not found"
        return None
    return f"unknown ref kind {ref.get('kind')!r}"


# --- the shared apply path --------------------------------------------------------------------------

def _add_resumes(conn, run_id, qid, decision_id, blocks) -> None:
    for b in blocks:
        conn.execute("INSERT OR IGNORE INTO resumes VALUES (?,?,?,?,?, 'pending', ?, ?)",
                     (f"{decision_id}:{b['task_id']}", run_id, qid, b["task_id"], b.get("resume_point"),
                      store.now(), store.now()))


def _record_decision(root, conn, run_id, q, source: str, option: dict | None, answer: dict) -> dict:
    """Inside tx: decision artifact + row, question state, budget effect, resume rows."""
    decision_id = f"{q['question_id']}-{source}"
    rel = f"decisions/{q['question_id']}.json"
    doc = {"schema_version": 1, "question_id": q["question_id"], "decision_id": decision_id,
           "resolution_source": source, "option": option, "option_version": q["option_version"], **answer}
    digest, _ = store.freeze(conn, run_id, reviews._run_dir(root, run_id), rel, pretty_json(doc))
    conn.execute("INSERT INTO question_decisions VALUES (?,?,?,?,?,?,?)",
                 (run_id, q["question_id"], decision_id, source, option and option["id"], rel, store.now()))
    conn.execute("UPDATE questions SET state='answered', resolution_source=?, updated_at=? WHERE run_id=? AND"
                 " question_id=?", (source, store.now(), run_id, q["question_id"]))
    effect = (option or {}).get("effect") or {}
    if effect:  # the same record the budget code already reads (reviews._extra)
        store.append_event(conn, run_id, "run_decision_recorded",
                           {"path": rel, "sha256": digest, "question": q["question_id"],
                            "extra_review_rounds": effect.get("extra_review_rounds", 0),
                            "extra_real_calls": effect.get("extra_real_calls", 0)})
    store.append_event(conn, run_id, "question_answered",
                       {"question_id": q["question_id"], "decision_id": decision_id, "source": source,
                        "choice": option and option["id"], "path": rel})
    _add_resumes(conn, run_id, q["question_id"], decision_id, json.loads(q["blocks"]))
    return {"decision_id": decision_id, "path": rel, "resolution_source": source,
            "choice": option and option["id"]}


def _norm(s: str) -> str:
    return re.sub(r"[\s.!~,。]+", " ", s.strip().lower()).strip()


def match_option(q, text: str) -> dict | None:
    """An answer that maps exactly onto one option (its id, label or an alias)."""
    t = _norm(text)
    hits = [o for o in json.loads(q["options"])
            if t in {_norm(x) for x in [o["id"], o["label"], *(o.get("aliases") or [])]}]
    return hits[0] if len(hits) == 1 else None


def _stale_reason(conn, root: Path, run, q, option_version) -> str | None:
    if run["state"] in TERMINAL:
        return f"run is {run['state']}"
    if q["state"] == "cancelled":
        return "question was cancelled"
    if (run["brief_version"], run["plan_version"]) != (q["brief_version"], q["plan_version"]):
        return "the spec or plan changed since the question was asked"
    plan = reviews.plan_of(conn, root, run)
    task = next((t for t in plan["tasks"] if t["task_id"] == q["task_id"]), None)
    if task is not None and f"{task['owner']}_lead" != q["owner_lead"]:
        return "the owning lead changed"
    if q["candidate_id"]:
        latest = reviews.latest_candidate(conn, run["run_id"], run["plan_version"], q["task_id"])
        if latest is None or latest["candidate_id"] != q["candidate_id"]:
            return "the candidate changed since the question was asked"
    if option_version is not None and option_version != q["option_version"]:
        return f"options v{option_version} are outdated (current v{q['option_version']})"
    return None


def apply_answer(root: Path, conn, run_id: str, qid: str, answer: dict, *, source: str, answer_key: str,
                 evidence: dict) -> dict:
    """The one apply path for terminal and Slack answers. `answer` is {"choice": id,
    "option_version"?: n} | {"hold": true} | {"answer": "text"} (delegate/free text)."""
    if not isinstance(answer, dict) or not ({"choice", "hold", "answer"} & set(answer)):
        raise MaestroError("answer needs choice, hold or answer", code="invalid_answer")
    with store.tx(conn):
        prior = conn.execute("SELECT result FROM question_answers WHERE run_id=? AND answer_key=?",
                             (run_id, answer_key)).fetchone()
        if prior is not None:  # redelivery / double click: the first committed result
            return {**json.loads(prior[0]), "duplicate": True}
        run, q = store.get_run(conn, run_id), _q(conn, run_id, qid)
        result = _apply(root, conn, run, q, answer, source)
        conn.execute("INSERT INTO question_answers (run_id, question_id, answer_key, source, outcome, result, evidence,"
                     " created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (run_id, qid, answer_key, source, result["outcome"], json.dumps(result),
                      json.dumps(evidence, ensure_ascii=False), store.now()))
        if result["outcome"] in ("stale", "invalid"):
            store.append_event(conn, run_id, "question_answer_rejected",
                               {"question_id": qid, "source": source, "reason": result["reason"]})
    if result["outcome"] == "applied":
        result["resumed"] = consume_resumes(root, conn, run_id)
    return {**result, "run_state": store.get_run(conn, run_id)["state"]}


def _apply(root, conn, run, q, answer: dict, source: str) -> dict:
    base = {"run_id": run["run_id"], "question_id": q["question_id"]}
    if q["state"] == "answered":
        first = conn.execute("SELECT * FROM question_decisions WHERE run_id=? AND question_id=?",
                             (run["run_id"], q["question_id"])).fetchone()
        return {**base, "outcome": "duplicate", "decision_id": first["decision_id"], "choice": first["choice"],
                "resolution_source": first["resolution_source"]}
    reason = _stale_reason(conn, root, run, q, answer.get("option_version"))
    if reason:
        return {**base, "outcome": "stale", "reason": reason}
    options = json.loads(q["options"])
    option = None
    if "choice" in answer:
        option = next((o for o in options if o["id"] == answer["choice"]), None)
        if option is None:
            return {**base, "outcome": "invalid", "reason": f"unknown option {answer['choice']!r}"}
    if answer.get("hold") or (option and option.get("hold")):
        conn.execute("UPDATE questions SET state='held', updated_at=? WHERE run_id=? AND question_id=?",
                     (store.now(), run["run_id"], q["question_id"]))
        store.append_event(conn, run["run_id"], "question_held", {"question_id": q["question_id"], "source": source})
        return {**base, "outcome": "held"}
    if option is None and not (isinstance(answer.get("answer"), str) and answer["answer"].strip()):
        return {**base, "outcome": "invalid", "reason": "empty answer"}
    resolution = "delegate" if q["route"] == "delegate" else "human"
    rec = _record_decision(root, conn, run["run_id"], q, resolution, option,
                           {"answer": answer.get("answer"), "label": option and option["label"], "via": source})
    return {**base, "outcome": "applied", **rec}


# --- resume and parking -----------------------------------------------------------------------------

def consume_resumes(root: Path, conn, run_id: str) -> list[dict]:
    """Resume ready tasks once per resume key; a task still blocked by another question waits."""
    out = []
    with store.tx(conn):
        run = store.get_run(conn, run_id)
        if run["state"] in TERMINAL:
            return []
        blocked = blocked_tasks(conn, run_id)
        pending = conn.execute("SELECT * FROM resumes WHERE run_id=? AND state='pending' ORDER BY created_at,"
                               " resume_key", (run_id,)).fetchall()
        for task_id in dict.fromkeys(r["task_id"] for r in pending):
            if task_id in blocked:
                continue
            rows = [r for r in pending if r["task_id"] == task_id]
            cur = conn.execute("UPDATE resumes SET state='consumed', updated_at=? WHERE run_id=? AND task_id=?"
                               " AND state='pending'", (store.now(), run_id, task_id))
            if cur.rowcount:
                item = {"task_id": task_id, "resume_keys": [r["resume_key"] for r in rows],
                        "resume_point": rows[0]["resume_point"]}
                store.append_event(conn, run_id, "task_resumed", item)
                out.append(item)
        if run["state"] == "needs_decision" and _resolvable(conn, root, run):
            store.apply_transition(conn, run_id, "decision_resolved", {"reason": "question_answered"})
            reviews._evaluate(conn, root, run_id, decided=True)
    return out


def _resolvable(conn, root, run) -> bool:
    """needs_decision ends when a plan task can run again and the reason for parking is answered."""
    if run["plan_version"] is None:
        return False
    tasks = [t["task_id"] for t in reviews.plan_of(conn, root, run)["tasks"]]
    if set(tasks) <= set(blocked_tasks(conn, run["run_id"])):
        return False
    parked = conn.execute("SELECT seq, payload FROM events WHERE run_id=? AND type='decision_required'"
                          " ORDER BY seq DESC LIMIT 1", (run["run_id"],)).fetchone()
    if parked is None:
        return False
    if json.loads(parked["payload"]).get("reason") == "open_questions":
        return True
    # parked for another reason (e.g. review budget): only a person's answer after that resolves it
    return any(json.loads(p[0]).get("source") == "human" for p in conn.execute(
        "SELECT payload FROM events WHERE run_id=? AND type='question_answered' AND seq>?",
        (run["run_id"], parked["seq"])))


def park_if_idle(root: Path, conn, run_id: str) -> bool:
    """Inside tx: needs_decision only when every plan task waits on a question, at least one of
    them needs a person, and no review job is still running (independent work)."""
    run = store.get_run(conn, run_id)
    if run["state"] not in ACTIVE or run["plan_version"] is None:
        return False
    tasks = [t["task_id"] for t in reviews.plan_of(conn, root, run)["tasks"]]
    blocked = blocked_tasks(conn, run_id)
    if not set(tasks) <= set(blocked):
        return False
    qids = sorted({q for t in tasks for q in blocked[t]})
    routes = {r[0] for r in conn.execute(f"SELECT route FROM questions WHERE run_id=? AND question_id IN"
                                         f" ({','.join('?' * len(qids))})", (run_id, *qids))}
    live = conn.execute("SELECT COUNT(*) FROM review_jobs WHERE run_id=? AND state IN ('queued','running')",
                        (run_id,)).fetchone()[0]
    if not routes & set(PERSON) or live:
        return False
    store.apply_transition(conn, run_id, "decision_required", {"reason": "open_questions", "questions": qids})
    return True


def cancel_open(conn, run_id: str) -> dict:
    """Inside tx (run cancel): open questions and pending resumes end; later answers apply 0 times."""
    q = conn.execute("UPDATE questions SET state='cancelled', updated_at=? WHERE run_id=? AND state IN"
                     " ('open','held')", (store.now(), run_id)).rowcount
    r = conn.execute("UPDATE resumes SET state='cancelled', updated_at=? WHERE run_id=? AND state='pending'",
                     (store.now(), run_id)).rowcount
    return {"questions_cancelled": q, "resumes_cancelled": r}


def listing(conn, run_id: str) -> dict:
    rows = conn.execute("SELECT * FROM questions WHERE run_id=? ORDER BY n", (run_id,)).fetchall()
    out = []
    for q in rows:
        d = conn.execute("SELECT decision_id, resolution_source, choice, path FROM question_decisions WHERE run_id=?"
                         " AND question_id=?", (run_id, q["question_id"])).fetchone()
        slack = conn.execute("SELECT state, slack_ts FROM slack_outbox WHERE run_id=? AND question_id=? AND"
                             " kind='question' ORDER BY created_at DESC LIMIT 1",
                             (run_id, q["question_id"])).fetchone()
        out.append({**view(q), "decision": dict(d) if d else None,
                    "slack": dict(slack) if slack else {"state": "not_queued"}})
    resumes = [dict(r) for r in conn.execute("SELECT resume_key, task_id, state FROM resumes WHERE run_id=?"
                                             " ORDER BY created_at, resume_key", (run_id,))]
    return {"run_id": run_id, "questions": out, "waiting_tasks": blocked_tasks(conn, run_id), "resumes": resumes}
