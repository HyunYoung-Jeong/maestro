"""Question box (spec 4.7, 4.4): `flow ask`, `flow questions`, `flow decide --question`.

Question state is tracked apart from run state. A question blocks only the tasks it names, but
any open question (worker ids included) keeps the run from `done`. The run parks in
`needs_decision` only when every plan task is blocked, a person must answer, and nothing else can
run (no live review job, no pending required response). Terminal and Slack answers share ONE
apply path (`apply_answer`). Every check that decides whether something is written (run state,
versions, candidate, lead, options, citations) runs inside the BEGIN IMMEDIATE transaction that
writes it. `consume_resumes` turns resume rows into `task_resumed` events exactly once per key.

Routing (`route`): document | delegate | human | unclassified. The classifier is Neon
(chief_orchestrator) through specialists.call (fake or agy, in a packet dir); a failed or
unconfigured call records `unclassified`. The runtime verifies every cited ref either way.
The runtime verifies citations itself (content hashes, supersession, conflicts, delegation index,
the run's branch history) and never trusts the classifier's own judgement of them. A document
route resolves a question only by choosing one of the asker's options (runtime ids A, B, ...);
its free text only explains. The classifier may add options, never replace the asker's.
"""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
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
  thread_key TEXT NOT NULL,           -- versions + scope + issue + candidate + lead + options
  state TEXT NOT NULL CHECK (state IN ('open','held','answered','cancelled','superseded')),
  route TEXT NOT NULL,                -- document | delegate | human | unclassified
  route_detail TEXT,
  resolution_source TEXT,             -- document | delegate | human, once resolved
  askers TEXT NOT NULL,               -- json list
  owner_lead TEXT NOT NULL,
  task_id TEXT NOT NULL, finding_id TEXT, criterion TEXT,
  brief_version INTEGER NOT NULL,
  plan_version INTEGER NOT NULL,
  candidate_id TEXT,                  -- latest candidate of task_id when asked (NULL: none yet)
  park_seq INTEGER,                   -- the decision_required event this question answers, if any
  issue TEXT NOT NULL,
  text TEXT NOT NULL,
  blocks TEXT NOT NULL,               -- json [{task_id, resume_point}]
  classification TEXT,                -- json, as returned by the classifier
  options TEXT NOT NULL,              -- json [{id, label, aliases?, effect?, hold?}]
  option_version INTEGER NOT NULL DEFAULT 1,
  slack_ts TEXT,                      -- latest posted parent DM message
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
  resume_key TEXT PRIMARY KEY,        -- <run_id>:<decision_id>:<task_id>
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
DELEGATION = re.compile(r"^delegated_decisions\.([0-9]+)$")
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
                             "candidate_id", "park_seq", "issue", "text", "option_version", "slack_ts")}
    for k in ("askers", "blocks", "options", "classification"):
        out[k] = json.loads(q[k]) if q[k] else None
    return out


def blocked_tasks(conn, run_id: str) -> dict[str, list[str]]:
    """task_id -> open/held question ids that block it (superseded questions block nothing)."""
    out: dict[str, list[str]] = {}
    for q in conn.execute("SELECT question_id, blocks FROM questions WHERE run_id=? AND state IN ('open','held')"
                          " ORDER BY n", (run_id,)):
        for b in json.loads(q["blocks"]):
            out.setdefault(b["task_id"], []).append(q["question_id"])
    return out


def open_blockers(conn, run_id: str) -> list[str]:
    """Open/held questions blocking any task, worker ids included: the run cannot be `done`."""
    return sorted({q for qs in blocked_tasks(conn, run_id).values() for q in qs})


def supersede_old(conn, run_id: str, brief_version: int, plan_version: int) -> int:
    """Inside the submit tx: questions of older spec/plan versions stop blocking; late answers are stale."""
    return conn.execute("UPDATE questions SET state='superseded', updated_at=? WHERE run_id=? AND state IN"
                        " ('open','held') AND (brief_version!=? OR plan_version!=?)",
                        (store.now(), run_id, brief_version, plan_version)).rowcount


# parks whose checkpoint needs what only its own answer carries (a ruling, an approval, who fixes)
ANSWER_ONLY = ("needs_user", "compute_budget_exceeded", "integration_checks_failed")


def supersede_checkpoint(conn, run_id: str, question: str | None = None) -> list[str]:
    """Inside the tx of a run decision (`flow decide --file`) that resolves a park: the checkpoint question
    asked for that park has its answer now, so it stops blocking and a later answer to it is stale. Not for
    a park in ANSWER_ONLY, and with `question`, only if that is the park's own open question."""
    park = conn.execute("SELECT seq, payload FROM events WHERE run_id=? AND type='decision_required' ORDER BY seq"
                        " DESC LIMIT 1", (run_id,)).fetchone()
    if park is None or json.loads(park["payload"]).get("reason") in ANSWER_ONLY:
        return []
    ids = [r[0] for r in conn.execute("SELECT question_id FROM questions WHERE run_id=? AND park_seq=? AND state IN"
                                      " ('open','held') ORDER BY n", (run_id, park["seq"]))]
    if question is not None and question not in ids:
        return []
    park = park["seq"]
    if ids:
        conn.execute(f"UPDATE questions SET state='superseded', updated_at=? WHERE run_id=? AND question_id IN"
                     f" ({','.join('?' * len(ids))})", (store.now(), run_id, *ids))
        store.append_event(conn, run_id, "checkpoint_superseded", {"questions": ids, "park_seq": park,
                                                                   "by": "run_decision"})
    return ids


# --- options ----------------------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"[\s.!~,。]+", " ", s.strip().lower()).strip()


def _check_options(options) -> None:
    bad = lambda msg: MaestroError(f"options: {msg}", code="invalid_question")
    if not isinstance(options, list):
        raise bad("must be a list")
    ids = []
    for o in options:
        if not isinstance(o, dict) or not all(isinstance(o.get(k), str) and o[k].strip() for k in ("id", "label")):
            raise bad("each option needs non-empty id and label strings")
        ids.append(o["id"])
        aliases = o.get("aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(a, str) and len(_norm(a)) >= 2 for a in aliases):
            raise bad(f"option {o['id']}: aliases must be a list of strings of 2+ characters")
        if not isinstance(o.get("hold", False), bool):
            raise bad(f"option {o['id']}: hold must be true or false")
        effect = o.get("effect") or {}
        if not isinstance(effect, dict):
            raise bad(f"option {o['id']}: effect must be a mapping")
        for k, v in effect.items():
            if k == "findings" and v in ("uphold", "dismiss") or k == "fix_task" and isinstance(v, str) and v:
                continue  # runtime-built rulings (checkpoint questions), never from a model's option
            if k not in ("extra_review_rounds", "extra_real_calls", "approve_compute") or isinstance(v, bool) or not isinstance(v, int) \
                    or v < 0:
                raise bad(f"option {o['id']}: effect {k!r} is not allowed")
    if len(ids) != len(set(ids)):
        raise bad(f"option ids must be unique: {ids}")


# Effects and aliases come only from these runtime-defined templates; an option from a model (the
# asker or the classifier) is {label} or {template} (a template brings its own label and aliases).
# The runtime assigns every option id (A, B, C...); a model-supplied id is dropped.
OPTION_TEMPLATES = {
    "extra_review_round": {"label": "이번 run만 리뷰 1회 추가", "aliases": ["이번 run만 한 번 더", "이번만 한 번 더 해"],
                           "effect": {"extra_review_rounds": 1}},
    "hold": {"label": "이 작업 보류", "aliases": ["보류"], "hold": True},
    "extra_real_calls": {"label": "이번 run만 실제 호출 3회 추가", "aliases": ["호출 추가"],
                         "effect": {"extra_real_calls": 3}},
    "retry": {"label": "다시 시도", "aliases": ["다시 해", "재시도"]},
    "approve_compute": {"label": "이번 run의 장시간 검사 승인", "aliases": ["검사 승인", "계산 승인"],
                        "effect": {"approve_compute": 1}},
    "uphold_findings": {"label": "지적대로 수정", "aliases": ["수정해"], "effect": {"findings": "uphold"}},
    "dismiss_findings": {"label": "지적 기각", "aliases": ["기각"], "effect": {"findings": "dismiss"}},
}


def _option_key(o) -> str:
    return f"template:{o['template']}" if o.get("template") else _norm(str(o.get("label") or ""))


def expand_options(options, start: int = 0) -> list[dict]:
    """Model-supplied options -> stored options with runtime ids (letters from `start`) and
    templates expanded, or invalid_question."""
    bad = lambda msg: MaestroError(f"options: {msg}", code="invalid_question")
    if not isinstance(options, list) or start + len(options) > 26:
        raise bad("must be a list of at most 26 options")
    out = []
    for i, o in enumerate(options):
        if not isinstance(o, dict) or set(o) - {"id", "label", "template"}:
            raise bad("an option is {label} or {template}; effects and aliases come only from templates "
                      f"{sorted(OPTION_TEMPLATES)}")
        oid = chr(ord("A") + start + i)
        if "template" in o:
            if not isinstance(o["template"], str) or o["template"] not in OPTION_TEMPLATES:
                raise bad(f"option {oid}: unknown template {o['template']!r}")
            out.append({"id": oid, **json.loads(json.dumps(OPTION_TEMPLATES[o["template"]])), "template": o["template"]})
        else:
            out.append({"id": oid, "label": o.get("label")})
    _check_options(out)
    return out


def match_option(options: list[dict], text: str) -> dict | None:
    """A reply that maps exactly onto one option: its runtime id, or a template's own label or
    alias (never text a model wrote)."""
    t = _norm(text)
    hits = [o for o in options if t in {_norm(x) for x in [o["id"], *([o["label"], *(o.get("aliases") or [])]
                                                                       if o.get("template") else [])]}]
    return hits[0] if len(hits) == 1 else None


# --- freshness and citations (call inside the writing tx) -------------------------------------------

def _plan_task(conn, root, run, task_id):
    return next((t for t in reviews.plan_of(conn, root, run)["tasks"] if t["task_id"] == task_id), None)


def _candidate(conn, run, task_id):
    c = reviews.latest_candidate(conn, run["run_id"], run["plan_version"], task_id)
    return c["candidate_id"] if c else None


def _stale_reason(conn, root: Path, run, q, option_version=None) -> str | None:
    if run["state"] in TERMINAL:
        return f"run is {run['state']}"
    if q["state"] in ("cancelled", "superseded"):
        return f"question was {q['state']}"
    if (run["brief_version"], run["plan_version"]) != (q["brief_version"], q["plan_version"]):
        return "the spec or plan changed since the question was asked"
    task = _plan_task(conn, root, run, q["task_id"])
    if task is not None and f"{task['owner']}_lead" != q["owner_lead"]:
        return "the owning lead changed"
    if _candidate(conn, run, q["task_id"]) != q["candidate_id"]:  # also: none then, one now
        return "the candidate changed since the question was asked"
    if option_version is not None and option_version != q["option_version"]:
        return f"options v{option_version} are outdated (current v{q['option_version']})"
    return None


def _decision_section(content: str, section: str) -> str | None:
    m = re.search(rf"^## {re.escape(section)}\n(.*?)(?=^## |\Z)", content, re.M | re.S)
    return m.group(1).strip() if m else None


def _ws(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _section(conn, root: Path, run, ref) -> str | None:
    """The text of a cited section (after _ref_problem accepted the ref)."""
    from .specialists import json_path, node_text  # late: specialists imports this module's callers
    if ref.get("kind") == "brief":
        brief = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
        return node_text(json_path(brief, str(ref.get("section", ""))))
    row = conn.execute("SELECT content FROM decisions WHERE decision_id=?", (ref.get("id"),)).fetchone()
    return _decision_section(row["content"], str(ref.get("section")))


def _run_head(conn, root: Path, run) -> str:
    """The commit this run builds on now: its lead or integration branch tip, else its base."""
    if run["plan_version"] is not None:
        ref = f"refs/heads/maestro/{run['run_id']}/{reviews.review_task(reviews.plan_of(conn, root, run))}"
        tip = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
                             capture_output=True, text=True).stdout.strip()
        if tip:
            return tip
    return run["base_sha"]


def _on_branch(conn, root: Path, run, row) -> bool:
    """The decision's commit is in the history of the branch this run builds on (not merely of the
    branch it was committed to)."""
    if not row["commit_sha"]:
        return False
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", row["commit_sha"],
                           _run_head(conn, root, run)], capture_output=True).returncode == 0


def eligible_decision(conn, root: Path, run, task_id: str | None, row) -> str | None:
    """Why a committed decision may not answer a question of this run and task, or None: it must be
    project- or run-scoped (this run), scoped `global` or to the task, in the history of the run's
    lead or integration branch, and not replaced by a committed decision."""
    if row["status"] != "committed":
        return f"decision {row['decision_id']} is not a committed decision"
    if row["run_id"] not in (None, run["run_id"]):
        return f"decision {row['decision_id']} belongs to another run"
    scope = re.search(r"^- scope: (.*)$", row["content"], re.M)
    if not scope or scope.group(1).strip() not in ("global", task_id):
        return f"decision {row['decision_id']} is scoped to {scope.group(1).strip() if scope else '?'!r}, not {task_id}"
    if conn.execute("SELECT 1 FROM decisions WHERE supersedes=? AND status='committed'",
                    (row["decision_id"],)).fetchone() or "- status: active" not in row["content"]:
        return f"decision {row['decision_id']} is superseded"
    if not _on_branch(conn, root, run, row):
        return f"decision {row['decision_id']} is not on the history of this run's branch"
    return None


def _ref_problem(conn, root: Path, run, ref, delegate: bool = False, task_id: str | None = None) -> str | None:
    from .specialists import json_path  # late
    if not isinstance(ref, dict):
        return "malformed ref"
    if ref.get("kind") == "brief":
        if ref.get("version") != run["brief_version"]:
            return f"brief v{ref.get('version')} is superseded (current v{run['brief_version']})"
        brief = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
        section = str(ref.get("section", ""))
        if delegate:  # a specific, existing delegated decision, never the container
            m = DELEGATION.match(section)
            if not m or int(m.group(1)) >= len(brief.get("delegated_decisions") or []):
                return f"no delegated decision at {section!r}"
            return None
        try:
            json_path(brief, section)
        except LookupError:
            return f"brief section {section!r} not found"
        return None
    if ref.get("kind") == "decision":
        row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (ref.get("id"),)).fetchone()
        if row is None or row["status"] != "committed":
            return f"decision {ref.get('id')!r} is not a committed decision"
        actual = sha256(row["content"].encode("utf-8"))  # the content itself, not stored metadata
        if not ref.get("sha256") or actual != row["content_sha256"] or actual != ref["sha256"]:
            return f"decision {row['decision_id']} content does not match its recorded/cited sha256"
        if problem := eligible_decision(conn, root, run, task_id, row):
            return problem
        if _decision_section(row["content"], str(ref.get("section"))) is None:
            return f"decision section {ref.get('section')!r} not found"
        return None
    return f"unknown ref kind {ref.get('kind')!r}"


def _quote_problem(conn, root: Path, run, ref) -> str | None:
    """A cited ref carries a verbatim quote (20+ characters) of its section's text."""
    quote = ref.get("quote")
    if not isinstance(quote, str) or len(_ws(quote)) < 20:
        return f"ref {ref.get('section')!r} has no quote of 20+ characters"
    if _ws(quote) not in _ws(_section(conn, root, run, ref) or ""):
        return f"the quote is not in {ref.get('kind')} section {ref.get('section')!r}"
    return None


def _conflict(conn, refs) -> str | None:
    """Two cited active decisions on the same scope that decide differently -> a person decides."""
    by_scope: dict[str, set[str]] = {}
    for r in refs:
        if r.get("kind") != "decision":
            continue
        row = conn.execute("SELECT content FROM decisions WHERE decision_id=?", (r.get("id"),)).fetchone()
        scope = re.search(r"^- scope: (.*)$", row["content"], re.M)
        by_scope.setdefault(scope.group(1) if scope else "", set()).add(
            _norm(_decision_section(row["content"], "Decision") or ""))
    clash = sorted(s for s, choices in by_scope.items() if len(choices) > 1)
    return f"cited decisions conflict on scope {clash}" if clash else None


def _verify(conn, root: Path, run, cls: dict | None, q) -> tuple[str, str | None]:
    """Inside tx. The runtime, not the classifier, decides whether a document/delegate route stands:
    a chosen option (document), refs that exist for this run and task, and a verbatim quote of each
    cited section. `q["options"]` are the asker's own options (before any the classifier adds)."""
    if cls is None:
        return "unclassified", "classifier failed"
    route = cls.get("route")
    if route not in ("document", "delegate"):
        return "human", cls.get("reason")
    refs = cls.get("refs") or []
    if not isinstance(refs, list) or not refs:
        return "human", f"{route} route rejected: uncited"
    for ref in refs:
        if problem := _ref_problem(conn, root, run, ref, task_id=q["task_id"]) or _quote_problem(conn, root, run, ref):
            return "human", f"{route} route rejected: {problem}"
    if problem := _conflict(conn, refs):
        return "human", f"{route} route rejected: {problem}"
    stated = {_norm(r["conclusion"]) for r in refs if isinstance(r.get("conclusion"), str) and r["conclusion"].strip()}
    if cls.get("conflict") or len(stated) > 1:  # the classifier may add caution, never remove it
        return "human", f"{route} route rejected: conflicting documents"
    if route == "document":  # a free-text answer cannot be bound to its quotes: it resolves only by choosing
        option = next((o for o in json.loads(q["options"]) if o["id"] == cls.get("choice")), None)
        if option is None:
            return "human", "document route rejected: no conclusion (it must choose one of the question's options)"
        if option.get("hold") or option.get("effect"):
            return "human", f"document route rejected: option {option['id']} needs a person"
    if route == "delegate" and not any(r.get("kind") == "brief" and not _ref_problem(conn, root, run, r, True)
                                       for r in refs):
        return "human", "delegate route rejected: no delegated_decisions.N basis"
    return route, None


# --- ask --------------------------------------------------------------------------------------------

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
    doc["options"] = expand_options(doc.get("options") or [])
    return doc


def _serves(conn, plan, run_id: str, task_id: str, blocked: list[str]) -> bool:
    """A question's task (which decides its decision scope) is a task it blocks, or the plan task a
    blocked worker works for: up its chain of delegations recorded under the current plan."""
    plan_ids = [t["task_id"] for t in plan["tasks"]]
    for b in blocked:
        seen = set()
        while b not in seen:
            if b == task_id:
                return True
            seen.add(b)
            row = conn.execute("SELECT parent_task_id FROM delegations WHERE run_id=? AND task_id=? AND"
                               " plan_version=?", (run_id, b, plan["plan_version"])).fetchone()
            if row is None:  # a plan task, or a worker the runtime never recorded under this plan
                break
            b = row[0]
    return False


def _next_n(conn, root: Path, run) -> int:
    """Q numbers never collide with the brief's clarification ids or attached answers (spec 4.1)."""
    used = [r[0] for r in conn.execute("SELECT n FROM questions WHERE run_id=?", (run["run_id"],))]
    brief = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
    used += [int(m.group(1)) for c in brief.get("clarifications", []) if (m := Q_RE.match(c.get("id", "")))]
    used += [int(m.group(1)) for (p,) in conn.execute("SELECT path FROM artifacts WHERE run_id=? AND path LIKE"
                                                      " 'answers/Q-%'", (run["run_id"],))
             if (m := Q_RE.match(Path(p).stem))]
    return max(used, default=0) + 1


def ask(root: Path, conn, run_id: str, doc, runtime_options: list[dict] | None = None) -> dict:
    """`runtime_options`: options the runtime itself built (ids, effects); never from a model or a file."""
    doc = _validate_ask(doc)
    if runtime_options is not None:
        _check_options(runtime_options)
        doc["options"] = runtime_options
    task_id = doc.get("task_id") or doc["blocked_tasks"][0]["task_id"]
    blocks = [{"task_id": b["task_id"], "resume_point": b.get("resume_point")} for b in doc["blocked_tasks"]]
    with store.tx(conn):  # every check sees the state this write commits against
        run = store.get_run(conn, run_id)
        if run["state"] in TERMINAL or run["plan_version"] is None:
            raise MaestroError(f"questions need an active, submitted run (state {run['state']})",
                               code="invalid_state")
        plan = reviews.plan_of(conn, root, run)
        if not _serves(conn, plan, run_id, task_id, [b["task_id"] for b in blocks]):
            raise MaestroError(f"task_id {task_id} is not a blocked task or the plan task a blocked worker serves",
                               code="invalid_question")
        task = _plan_task(conn, root, run, task_id) or plan["tasks"][0]
        owner = doc.get("owner_lead") or f"{task['owner']}_lead"
        cand = _candidate(conn, run, task_id)  # the same task id the answer is checked against
        options = doc.get("options") or []
        thread_key = sha256(canonical_json([run["brief_version"], run["plan_version"], doc.get("scope") or task_id,
                                            doc["issue"].strip(), cand, owner, options]))
        park_seq = None
        if doc.get("checkpoint"):  # this question asks for the decision the run is parked on
            if run["state"] != "needs_decision":
                raise MaestroError("checkpoint questions need a needs_decision run", code="invalid_state")
            park_seq = conn.execute("SELECT MAX(seq) FROM events WHERE run_id=? AND type='decision_required'",
                                    (run_id,)).fetchone()[0]
        same = conn.execute("SELECT * FROM questions WHERE run_id=? AND thread_key=? AND state IN ('open','held')"
                            " ORDER BY n DESC LIMIT 1", (run_id, thread_key)).fetchone()
        if same is not None:  # one thread: keep every asker and every affected task (never a closed one)
            askers, old = json.loads(same["askers"]), json.loads(same["blocks"])
            if doc["asker"] not in askers:
                askers.append(doc["asker"])
            old += [b for b in blocks if b["task_id"] not in {o["task_id"] for o in old}]
            conn.execute("UPDATE questions SET askers=?, blocks=?, updated_at=? WHERE run_id=? AND question_id=?",
                         (json.dumps(askers), json.dumps(old), store.now(), run_id, same["question_id"]))
            store.append_event(conn, run_id, "question_merged",
                               {"question_id": same["question_id"], "asker": doc["asker"],
                                "tasks": [b["task_id"] for b in blocks]})
            qid, merged = same["question_id"], True
        else:
            n = _next_n(conn, root, run)
            qid, merged, ts = f"Q-{n}", False, store.now()
            conn.execute("INSERT INTO questions (run_id, question_id, n, thread_key, state, route, askers, owner_lead,"
                         " task_id, finding_id, criterion, brief_version, plan_version, candidate_id, park_seq, issue,"
                         " text, blocks, options, created_at, updated_at) VALUES (?,?,?,?, 'open','unclassified',"
                         " ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, qid, n, thread_key, json.dumps([doc["asker"]]), owner, task_id,
                          doc.get("finding_id"), doc.get("criterion"), run["brief_version"], run["plan_version"],
                          cand, park_seq, doc["issue"].strip(), doc["text"], json.dumps(blocks), json.dumps(options),
                          ts, ts))
            store.append_event(conn, run_id, "question_registered",
                               {"question_id": qid, "asker": doc["asker"], "owner_lead": owner,
                                "tasks": [b["task_id"] for b in blocks]})
    if not merged and doc.get("checkpoint") and doc["asker"] == "runtime":  # ensure_checkpoint: a person answers
        with store.tx(conn):
            conn.execute("UPDATE questions SET route='human', route_detail='checkpoint', updated_at=? WHERE run_id=? AND"
                         " question_id=?", (store.now(), run_id, qid))
            store.append_event(conn, run_id, "decision_requested", {"question_id": qid, "route": "human",
                                                                    "checkpoint": True})
    elif not merged:
        try:
            _classify(root, conn, run_id, qid)
        except Exception as e:  # noqa: BLE001  the question stays unclassified and parks like any other
            _unclassified(conn, run_id, qid, f"classification not applied ({getattr(e, 'code', type(e).__name__)}: {e})")
    consume_resumes(root, conn, run_id)
    with store.tx(conn):
        park_if_idle(root, conn, run_id)
    return {"run_id": run_id, "merged": merged, **view(_q(conn, run_id, qid)),
            "run_state": store.get_run(conn, run_id)["state"]}


def register_open_questions(root: Path, conn, run_id: str, open_qs: list[dict]) -> list[dict]:
    """After a submit: every REQUIRED brief.open_questions entry becomes a runtime question blocking its
    tasks (so they cannot run or complete unanswered); optional ones are recorded for reference only.
    An entry answered already under the same brief version is not asked again (a plan-only change)."""
    run = store.get_run(conn, run_id)
    out = []
    for oq in open_qs:
        issue = f"brief open question {oq['key']}"
        if not oq["required"]:
            with store.tx(conn):
                store.append_event(conn, run_id, "open_question_noted", {"key": oq["key"], "required": False})
            out.append({"key": oq["key"], "required": False, "question_id": None})
            continue
        prior = conn.execute("SELECT question_id, state FROM questions WHERE run_id=? AND issue=? AND brief_version=?"
                             " AND state IN ('answered','open') ORDER BY n DESC LIMIT 1",
                             (run_id, issue, run["brief_version"])).fetchone()
        if prior is not None:  # answered, or already asked (a retry after a crash, a drive start): never twice
            out.append({"key": oq["key"], "required": True, "question_id": prior[0],
                        "answered": prior[1] == "answered", "state": prior[1]})
            continue
        q = ask(root, conn, run_id, {"asker": "brief", "issue": issue, "text": oq["text"],
                                     "blocked_tasks": [{"task_id": t, "resume_point": "before_implementation"}
                                                       for t in oq["task_ids"]],
                                     "task_id": oq["task_ids"][0],
                                     "options": [{"label": o["label"]} for o in oq["options"]]})
        out.append({"key": oq["key"], "required": True, "question_id": q["question_id"], "state": q["state"]})
    return out


CHECKPOINT_OPTIONS = {  # park reason -> option templates that resolve it (hold always last)
    "review_budget_exhausted": ["extra_review_round"],
    "checks_fix_budget_exhausted": ["extra_review_round"],
    "real_call_cap": ["extra_real_calls"],
    "needs_user": ["uphold_findings", "dismiss_findings"],
    "compute_budget_exceeded": ["approve_compute"],
}
REASON_TEXT = {
    "review_budget_exhausted": "리뷰 예산을 모두 썼는데 해결되지 않은 지적이 남았습니다",
    "checks_fix_budget_exhausted": "등록된 검사가 계속 실패했고 수정 호출 한도를 모두 썼습니다",
    "checks_environment_error": "검사를 실행할 수 없습니다(도구 없음 등 환경 문제). 환경을 고친 뒤 다시 시도할 수 있습니다",
    "real_call_cap": "이 run의 실제 모델 호출 한도에 도달했습니다",
    "compute_budget_exceeded": "검사의 최대 실행 시간이 계산 예산([compute] budget_seconds)을 넘어 실행 전에 승인이 필요합니다",
    "needs_user": "리뷰 지적 중 사람의 판단이 필요한 항목이 있습니다",
    "lead_no_changes": "리드 호출이 아무 파일도 바꾸지 않았습니다",
    "packet_blocked": "컨텍스트 패킷이 막혔습니다(필수 자료 누락 또는 비밀 정보)",
    "evidence_incomplete": "수정할 결함은 없지만 완료에 필요한 실행 근거가 없거나 손상됐습니다. 근거 복구가 필요합니다. "
                           "다시 시도하면 같은 후보를 다시 리뷰하고, 손상된 근거는 검사를 다시 실행해 새로 만듭니다",
    "integration_checks_failed": "각 작업의 검사는 통과했지만 통합 검사가 실패했습니다. 어느 작업이 고칠지 정해 주세요",
}


def ensure_checkpoint(root: Path, conn, run_id: str) -> dict | None:
    """A run parked in needs_decision for a reason other than open questions gets ONE answerable question
    linked to that park (checkpoint), with options that resolve it, so a person can answer from Slack.
    Returns the question view, or None (not parked, parked on questions, or already asked)."""
    run = store.get_run(conn, run_id)
    if run["state"] != "needs_decision" or run["plan_version"] is None:
        return None
    park = conn.execute("SELECT seq, payload FROM events WHERE run_id=? AND type='decision_required' ORDER BY seq DESC"
                        " LIMIT 1", (run_id,)).fetchone()
    info = json.loads(park["payload"]) if park else {}
    if park is None or info.get("reason") == "open_questions" or conn.execute(
            "SELECT 1 FROM questions WHERE run_id=? AND park_seq=?", (run_id, park["seq"])).fetchone():
        return None
    reason = info.get("reason") or "unknown"
    plan = reviews.plan_of(conn, root, run)
    tasks = [t["task_id"] for t in plan["tasks"]]
    runtime = None
    if reason == "integration_checks_failed":
        runtime = [{"id": chr(ord("A") + i), "label": f"{t['task_id']} ({t['owner']}) 이 수정",
                    "effect": {"fix_task": t["task_id"]}} for i, t in enumerate(plan["tasks"])]
        runtime.append({"id": chr(ord("A") + len(runtime)), **OPTION_TEMPLATES["hold"], "template": "hold"})
        options = []
    else:
        templates = CHECKPOINT_OPTIONS.get(reason, ["retry"])
        if reason == reviews.EVIDENCE:  # recovery is another review round; a damaged record or another commit is no matter of opinion
            templates = ["retry" if info["round"] < info["max_review_rounds"] else "extra_review_round"] + \
                ([] if info["evidence"] or info.get("moved") else ["dismiss_findings"])
        options = [{"template": t} for t in templates + ["hold"]]
    detail = []
    for f in info.get("findings") or []:
        detail.append(f"- {f.get('scope_id', '')} {f.get('id')} [{f.get('severity')}] {f.get('location', '')}")
    for e in info.get("evidence") or []:
        detail.append(f"- 근거 {e.get('check') or '검증 기록'}: {e['reason']}" + (f" ({e['path']})" if e.get("path") else ""))
    for m in info.get("moved") or []:
        detail.append(f"- 작업 트리 {m.get('task_id')}이(가) 복구 대상 후보 {info['candidate_sha'][:12]}와 다릅니다 ({m['reason']}). "
                      f"{(m.get('reviewed_sha') or info['candidate_sha'])[:12]} 커밋으로 되돌린 뒤 다시 시도하세요")
    for c in info.get("checks") or []:
        if c.get("status") != "passed":
            detail.append(f"- 검사 {c.get('check')}: {c.get('status')} ({c.get('reason') or 'exit ' + str(c.get('exit_code'))})")
    if info.get("statuses"):
        detail.append(f"- 응답 상태: {', '.join(info['statuses'])}")
    text = (f"[{run_id}] {REASON_TEXT.get(reason, reason)}." + ("\n" + "\n".join(detail[:12]) if detail else "")
            + "\n선택지 중 하나를 골라 주세요.")
    return ask(root, conn, run_id, {"asker": "runtime", "issue": f"checkpoint {reason} @{park['seq']}", "text": text,
                                    "checkpoint": True, "task_id": tasks[0], "options": options,
                                    "blocked_tasks": [{"task_id": t, "resume_point": f"checkpoint:{reason}"} for t in tasks]},
               runtime_options=runtime)


# --- classification -------------------------------------------------------------------------------

def _classify(root: Path, conn, run_id: str, qid: str) -> None:
    run = store.get_run(conn, run_id)
    q = _q(conn, run_id, qid)
    cls, why = _call_classifier(root, conn, run, q)  # the model call holds no lock
    with store.tx(conn):  # re-read and re-check everything against what this tx commits
        run, q = store.get_run(conn, run_id), _q(conn, run_id, qid)
        if q["state"] != "open":
            return
        if cls is None:
            route, detail = "unclassified", why
        elif stale := _stale_reason(conn, root, run, q):
            route, detail = "unclassified", f"changed during classification: {stale}"
        else:
            route, detail = _verify(conn, root, run, cls, q)
        options, version = json.loads(q["options"]), q["option_version"]
        new = (cls or {}).get("options") or []
        try:  # the classifier may add options, never replace or remove the asker's own
            seen = {_option_key(o) for o in options}
            added = expand_options([o for o in new if not (isinstance(o, dict) and _option_key(o) in seen)],
                                   start=len(options))
        except MaestroError as e:
            route, detail, added = "unclassified", f"classifier options rejected: {e}", []
        if added:
            options, version = options + added, version + 1  # any change to the options is a new version
        if cls is not None and cls.get("recommendation") is not None:  # follows the runtime's renumbering
            cls = {**cls, "recommendation": _recommended(cls, json.loads(q["options"]), added)}
        if route in ("document", "delegate") and any(o.get("effect") for o in options):
            route, detail = "human", "the options change the budget: a person decides"
        conn.execute("UPDATE questions SET route=?, route_detail=?, classification=?, options=?, option_version=?,"
                     " updated_at=? WHERE run_id=? AND question_id=?",
                     (route, detail, json.dumps(cls) if cls is not None else None, json.dumps(options), version,
                      store.now(), run_id, qid))
        store.append_event(conn, run_id, "question_classified", {"question_id": qid, "route": route, "detail": detail})
        if route == "document":  # the chosen option next to the quotes that settle it, for audit
            option = next(o for o in options if o["id"] == cls["choice"])
            _record_decision(root, conn, run_id, _q(conn, run_id, qid), "document", option,
                             {"explanation": cls.get("answer"), "refs": cls["refs"],
                              "quotes": [{"kind": r["kind"], "section": r.get("section"), "quote": r["quote"]}
                                         for r in cls["refs"]]})
        elif route == "delegate":
            store.append_event(conn, run_id, "question_delegated", {"question_id": qid, "owner_lead": q["owner_lead"],
                                                                     "refs": cls.get("refs")})
        else:
            store.append_event(conn, run_id, "decision_requested", {"question_id": qid, "route": route})


def _recommended(cls: dict, original: list[dict], added: list[dict]) -> str | None:
    """The runtime id of the option the classifier recommended (its own option ids are renumbered,
    a duplicate of an asker option maps onto it), or None if it names nothing."""
    rec, own = cls["recommendation"], [o for o in cls.get("options") or [] if isinstance(o, dict)]
    mine = next((o for o in own if o.get("id") == rec), None)
    if mine is None:
        return rec if any(o["id"] == rec for o in original) else None
    key = _option_key(mine)
    return next((o["id"] for o in original + added if _option_key(o) == key), None)


def _unclassified(conn, run_id: str, qid: str, detail: str) -> None:
    with store.tx(conn):
        if conn.execute("UPDATE questions SET route='unclassified', route_detail=?, updated_at=? WHERE run_id=? AND"
                        " question_id=? AND state='open'", (detail[:500], store.now(), run_id, qid)).rowcount:
            store.append_event(conn, run_id, "question_classified",
                               {"question_id": qid, "route": "unclassified", "detail": detail[:500]})


def _call_classifier(root: Path, conn, run, q) -> tuple[dict | None, str | None]:
    """Neon (chief_orchestrator) through specialists.call: a packet dir outside the repo holding the
    redacted question, the frozen brief and the committed decisions. Returns (classification, None)
    or (None, why). Advisory only: _verify checks every cited ref."""
    from . import specialists  # late: specialists imports reviews, which this module's callers import
    try:
        question = {**{k: q[k] for k in ("question_id", "issue", "text", "task_id", "criterion", "brief_version",
                                         "plan_version")},
                    "options": [{"id": o["id"], "label": o["label"]} for o in json.loads(q["options"])]}
        brief = reviews._frozen_json(conn, root, run["run_id"], f"brief-v{run['brief_version']}.json")
        decided = [{"decision_id": r["decision_id"], "sha256": r["content_sha256"], "content": r["content"]}
                   for r in conn.execute("SELECT * FROM decisions WHERE status='committed' AND (run_id IS NULL OR"
                                         " run_id=?) ORDER BY created_at DESC LIMIT 50", (run["run_id"],))
                   if not eligible_decision(conn, root, run, q["task_id"], r)]
        inputs = {name: json.dumps(specialists.redact_deep(doc), ensure_ascii=False, indent=1) for name, doc in
                  (("question.json", question), ("brief.json", brief), ("decisions.json", decided))}
        job_id = f"classify-{q['question_id']}-{uuid.uuid4().hex[:6]}"
        res, attempts = specialists.call(root, conn, run, CLASSIFIER_ROLE, "classify", job_id, inputs,
                                         specialists.CLASSIFY_SCHEMA, specialists.PROMPTS["classify"],
                                         default={"route": "human"})
    except Exception as e:  # noqa: BLE001  the question stays unclassified and parks like any other
        code = getattr(e, "code", type(e).__name__)
        return None, f"classifier not run ({code}: {e})"[:500]
    if res is not None and res.ok:
        return res.payload, None
    last = attempts[-1] if attempts else {}
    why = (f"{res.failure}: {res.failure_detail}" if res is not None
           else f"{last.get('refused')}: {last.get('detail')}")
    return None, f"classifier failed ({why})"[:500]


# --- the shared apply path --------------------------------------------------------------------------

def _add_resumes(conn, run_id, qid, decision_id, blocks) -> None:
    for b in blocks:
        conn.execute("INSERT OR IGNORE INTO resumes VALUES (?,?,?,?,?, 'pending', ?, ?)",
                     (f"{run_id}:{decision_id}:{b['task_id']}", run_id, qid, b["task_id"], b.get("resume_point"),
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
                            "extra_real_calls": effect.get("extra_real_calls", 0),
                            **({"approve_compute": effect["approve_compute"]} if effect.get("approve_compute") else {})})
    store.append_event(conn, run_id, "question_answered",
                       {"question_id": q["question_id"], "decision_id": decision_id, "source": source,
                        "choice": option and option["id"], "path": rel, "park_seq": q["park_seq"]})
    _add_resumes(conn, run_id, q["question_id"], decision_id, json.loads(q["blocks"]))
    from . import autopilot  # late: the follow-up is owed in the same transaction as the decision
    autopilot.schedule(conn, run_id, decision_id, f"question {q['question_id']} answered ({source})", q["question_id"])
    return {"decision_id": decision_id, "path": rel, "resolution_source": source,
            "choice": option and option["id"]}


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
            result = {**json.loads(prior[0]), "duplicate": True}
        else:
            run, q = store.get_run(conn, run_id), _q(conn, run_id, qid)
            result = _apply(root, conn, run, q, answer, source)
            conn.execute("INSERT INTO question_answers (run_id, question_id, answer_key, source, outcome, result,"
                         " evidence, created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (run_id, qid, answer_key, source, result["outcome"], json.dumps(result),
                          json.dumps(evidence, ensure_ascii=False), store.now()))
            if result["outcome"] in ("stale", "invalid"):
                store.append_event(conn, run_id, "question_answer_rejected",
                                   {"question_id": qid, "source": source, "reason": result["reason"]})
    if result["outcome"] in ("applied", "duplicate"):  # a replay still finishes an interrupted resume
        result["resumed"] = consume_resumes(root, conn, run_id)
    return {**result, "run_state": store.get_run(conn, run_id)["state"]}


def _apply(root, conn, run, q, answer: dict, source: str) -> dict:
    """Inside tx: every validity check against the state this transaction commits."""
    base = {"run_id": run["run_id"], "question_id": q["question_id"]}
    if q["state"] == "answered":
        first = conn.execute("SELECT * FROM question_decisions WHERE run_id=? AND question_id=?",
                             (run["run_id"], q["question_id"])).fetchone()
        return {**base, "outcome": "duplicate", "decision_id": first["decision_id"], "choice": first["choice"],
                "resolution_source": first["resolution_source"]}
    if reason := _stale_reason(conn, root, run, q, answer.get("option_version")):
        return {**base, "outcome": "stale", "reason": reason}
    if q["route"] == "delegate":  # the delegation basis must still hold when the lead answers
        route, detail = _verify(conn, root, run, json.loads(q["classification"] or "null"), q)
        if route != "delegate":
            return {**base, "outcome": "stale", "reason": f"delegation no longer valid: {detail}"}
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
    if option is None and q["route"] == "delegate" and options:  # the free text only explains a choice
        return {**base, "outcome": "invalid", "reason": "a delegated question with options is answered by choosing one"}
    resolution = "delegate" if q["route"] == "delegate" else "human"
    rec = _record_decision(root, conn, run["run_id"], q, resolution, option,
                           {"answer": answer.get("answer"), "label": option and option["label"], "via": source})
    return {**base, "outcome": "applied", **rec}


# --- resume and parking -----------------------------------------------------------------------------

def consume_resumes(root: Path, conn, run_id: str) -> list[dict]:
    """Resume ready tasks once per resume key; a task still blocked by another question waits.
    Then re-evaluate the run: unpark when allowed, and let a waiting `responding` run complete."""
    out = []
    with reviews.evaluating(root, conn, run_id):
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
        elif run["state"] == "responding":  # a completion held back only by a question can go now
            reviews._evaluate(conn, root, run_id)
    return out


def _resolvable(conn, root, run) -> bool:
    """needs_decision ends when a plan task can run again and the park's own question is answered."""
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
    # parked for another reason (review budget, needs_user, ...): only a person's answer to a
    # question linked to THIS park (asked with "checkpoint": true) resolves it
    return any(p.get("source") == "human" and p.get("park_seq") == parked["seq"]
               for p in (json.loads(r[0]) for r in conn.execute(
                   "SELECT payload FROM events WHERE run_id=? AND type='question_answered' AND seq>?",
                   (run["run_id"], parked["seq"]))))


def park_if_idle(root: Path, conn, run_id: str) -> bool:
    """Inside tx: needs_decision only when every plan task waits on a question, at least one of
    them needs a person, and nothing else can run: no live review job, no pending response."""
    run = store.get_run(conn, run_id)
    if run["state"] not in ACTIVE or run["state"] == "responding" or run["plan_version"] is None:
        return False  # responding: a required response is runnable work
    # the plan's tasks only: a missing review policy blocks review and completion, never parking
    tasks = [t["task_id"] for t in reviews._frozen_json(conn, root, run_id, f"plan-v{run['plan_version']}.json")["tasks"]]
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
