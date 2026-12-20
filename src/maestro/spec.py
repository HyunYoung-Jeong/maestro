"""Brief v2 and plan v3 validation: JSON Schema (fastjsonschema), then semantic checks."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Callable

import fastjsonschema

from . import MaestroError
from .artifacts import migrate, sha256

LEADS = ("claude", "codex")
SINGLE_LEAD_MODES = {"claude_lead": "claude", "codex_lead": "codex"}
MVP_MODES = (*SINGLE_LEAD_MODES, "parallel")
# spec §2.5: the context level each review mode runs at (blind is L0, reconciliation is a phase)
MODE_LEVELS = {"independent": ("L1",), "context_aware": ("L2", "L3"), "blind": ("L0",),
               "adversarial": ("L0", "L1", "L2")}
PHASES = ("initial", "reveal", "reconciliation")   # spec §4.10, always in this order


def phase_problem(phases) -> str | None:
    """A slot's phases start with `initial` and keep the order initial -> reveal -> reconciliation."""
    if not phases or phases[0] != "initial":
        return "phases must start with 'initial'"
    if [p for p in PHASES if p in phases] != list(phases):
        return f"phases must keep the order {list(PHASES)}"
    return None


def _fail(kind: str, msg: str, **details):
    raise MaestroError(f"{kind}: {msg}", code=f"invalid_{kind}", **details)


@cache
def _validator(name: str):
    return fastjsonschema.compile(json.loads(files("maestro").joinpath("schemas", name).read_text("utf-8")))


def _floats(obj, path="$"):
    if isinstance(obj, float):
        yield path
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _floats(v, f"{path}[{i}]")


def _schema(doc, kind: str, name: str):
    # JSON Schema "integer" accepts 1.0; our schemas have no non-integer numbers, so any float
    # is rejected (otherwise brief_version 1.0 would freeze as brief-v1.0.json beside brief-v1.json).
    bad = next(_floats(doc), None)
    if bad:
        _fail(kind, f"schema violation: {bad} must be an integer, not a float")
    try:
        _validator(name)(doc)
    except fastjsonschema.JsonSchemaException as e:
        _fail(kind, f"schema violation: {e.message}")


def _dupes(values) -> list:
    return sorted(v for v, n in Counter(values).items() if n > 1)


def validate_brief(brief, run_id: str, run_dir: Path, recorded: Callable[[str], str | None]) -> dict:
    """`recorded(path)` returns the sha256 the store recorded for a run file, or None."""
    migrate(brief, "brief", 2)
    _schema(brief, "brief", "brief-v2.schema.json")
    if brief["run_id"] != run_id:
        _fail("brief", f"run_id {brief['run_id']!r} does not match run {run_id!r}")

    # Context bundle must be one the runtime fixed for this run, unchanged on disk.
    ctx_ref = brief["context_ref"]
    ctx_sha = recorded(ctx_ref)
    ctx_path = run_dir / ctx_ref
    ctx_data = ctx_path.read_bytes() if ctx_path.is_file() and not ctx_path.is_symlink() else None
    if ctx_sha is None or ctx_data is None or sha256(ctx_data) != ctx_sha:
        _fail("brief", f"context_ref {ctx_ref!r} is not a fixed context bundle of this run")
    context = json.loads(ctx_data)  # exactly the bytes that were hashed
    known_decisions = {d["id"] for d in context["decisions"]}
    unknown = [d for d in brief["decision_refs"] if d not in known_decisions]
    if unknown:
        _fail("brief", f"decision_refs not in {ctx_ref}: {unknown}", refs=unknown)

    q_ids = [c["id"] for c in brief["clarifications"]]
    if dup := _dupes(q_ids):
        _fail("brief", f"duplicate clarification ids: {dup}")
    if dup := _dupes(a["id"] for a in brief["acceptance"]):
        _fail("brief", f"duplicate acceptance ids: {dup}")

    for c in brief["clarifications"]:
        if c["source"] != "user_verbatim":
            continue
        ref = c.get("answer_ref")
        if ref is None:
            _fail("brief", f"{c['id']} is user_verbatim but has no answer_ref")
        expected = f"answers/{c['id']}.md"
        if ref["path"] != expected:
            _fail("brief", f"{c['id']}.answer_ref.path must be {expected!r}")
        stored = recorded(expected)
        path = run_dir / expected
        if stored is None or not path.is_file():
            _fail("brief", f"{c['id']}: no attached answer; run attach-answer first")
        data = path.read_bytes()
        if not (ref["sha256"] == stored == sha256(data)):
            _fail("brief", f"{c['id']}.answer_ref.sha256 does not match the attached answer bytes")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            _fail("brief", f"{c['id']}: attached answer is not valid UTF-8")
        if text != c["answer"]:
            _fail("brief", f"{c['id']}.answer is not exactly the attached answer text")

    oq = [q for q in brief["open_questions"] if isinstance(q, dict)]
    if dup := _dupes(q["id"] for q in oq):
        _fail("brief", f"duplicate open question ids: {dup}")
    ac_known = {a["id"] for a in brief["acceptance"]}
    for q in oq:
        if bad := sorted(set(q.get("criteria", [])) - ac_known):
            _fail("brief", f"{q['id']}.criteria references unknown acceptance ids: {bad}")

    known_q = set(q_ids)
    for ac in brief["acceptance"]:
        bad = [q for q in ac.get("basis", []) if q not in known_q]
        if bad:
            _fail("brief", f"{ac['id']}.basis references unknown question ids: {bad}", refs=bad)
    return brief


def open_questions(brief: dict, plan: dict) -> list[dict]:
    """brief.open_questions in one form: {key, text, required, task_ids, options}. A plain string is a
    legacy entry and counts as REQUIRED (an unanswered question is never dropped silently); a question
    the run may go on without must say `"required": false`. Unknown task ids are an invalid plan."""
    tasks = [t["task_id"] for t in plan["tasks"]]
    out = []
    for i, q in enumerate(brief["open_questions"]):
        if isinstance(q, str):
            q = {"id": f"open_questions.{i}", "text": q, "required": True}
        if bad := sorted(set(q.get("task_ids") or []) - set(tasks)):
            _fail("plan", f"open question {q['id']} names tasks not in the plan: {bad}")
        if len(q.get("options") or []) > 25:  # the question box adds `hold` and shows at most 26 (A-Z)
            _fail("brief", f"open question {q['id']} has more than 25 options")
        out.append({"key": q["id"], "text": q["text"], "required": q["required"],
                    "task_ids": q.get("task_ids") or tasks, "options": q.get("options") or []})
    return out


def _check_path(p: str) -> str:
    parts = p.rstrip("/").split("/")
    if p.startswith("/") or "\\" in p or any(s in ("", ".", "..") for s in parts):
        _fail("plan", f"owned path {p!r} must be repo-relative (file, or directory ending in '/')")
    return p


def norm_path(p: str) -> str:
    """The one comparison form for scope, overlap and policy matching: Unicode NFC, then casefold.
    Two spellings that a case-insensitive or normalising filesystem treats as one path compare
    equal (a collision is an overlap, never two separate scopes)."""
    return unicodedata.normalize("NFC", p).casefold()


def _overlap(a: str, b: str) -> bool:
    """Path-component prefix overlap: `tests/` covers `tests/x` but not `tests_old/`. A path without a
    trailing '/' may still be a directory, so `pkg/a` and `pkg/a/b.py` overlap too."""
    a, b = norm_path(a).rstrip("/"), norm_path(b).rstrip("/")
    return a == b or b.startswith(a + "/") or a.startswith(b + "/")


# when a plan specialist job may run (ADR-0019), in order: a job may depend only on jobs of the same or
# an earlier stage, and a job that runs before implementation cannot depend on (or cite) a task
SPECIALIST_STAGES = ("before_implementation", "after_tasks", "after_review")
DOC_REVIEWERS = ("claude", "codex")
_INPUT = re.compile(r"^(brief|run:[^\s]+|task:(T-[1-9][0-9]*)(:[^\s]+)?)$")


def _check_specialist_jobs(jobs: list, task_ids: set) -> None:
    """plan.specialist_jobs (ADR-0019): unique ids, known acyclic dependencies, stage order, inputs
    that cite only brief/run artifacts or tasks the job depends on, documents reviewed by both leads."""
    ids = [j["job_id"] for j in jobs]
    if dup := _dupes(ids):
        _fail("plan", f"duplicate specialist job ids: {dup}")
    by_id = {j["job_id"]: j for j in jobs}
    for j in jobs:
        jid, stage = j["job_id"], SPECIALIST_STAGES.index(j["when"])
        if unknown := [d for d in j["depends_on"] if d not in by_id and d not in task_ids or d == jid]:
            _fail("plan", f"{jid}: unknown or self dependencies {unknown}", refs=unknown)
        for d in j["depends_on"]:
            if d in task_ids and stage == 0:
                _fail("plan", f"{jid} runs before_implementation and cannot depend on task {d}")
            if d in by_id and SPECIALIST_STAGES.index(by_id[d]["when"]) > stage:
                _fail("plan", f"{jid} ({j['when']}) cannot depend on {d} ({by_id[d]['when']}), which runs later")
        for ref in j["inputs"]:
            m = _INPUT.match(ref)
            if m is None:
                _fail("plan", f"{jid}: input {ref!r} must be brief, run:<artifact>, task:<T> or task:<T>:<path>")
            if m.group(2) and m.group(2) not in j["depends_on"]:
                _fail("plan", f"{jid}: input {ref} cites task {m.group(2)}, which must be in depends_on")
        if j["kind"] == "document":
            if not j["inputs"]:
                _fail("plan", f"{jid}: a document job needs inputs (its evidence)")
            if sorted(j.get("reviewers", DOC_REVIEWERS)) != sorted(DOC_REVIEWERS):
                _fail("plan", f"{jid}: a document is reviewed independently by exactly {list(DOC_REVIEWERS)}")
            if j["budget"] < 1 + len(DOC_REVIEWERS):
                _fail("plan", f"{jid}: a document's budget must cover its draft and {len(DOC_REVIEWERS)} reviews "
                              f"(>= {1 + len(DOC_REVIEWERS)} calls)")
        elif j.get("reviewers"):
            _fail("plan", f"{jid}: only document jobs have reviewers")
    left = set(ids)  # dependency cycles: peel off jobs whose job dependencies are all peeled (Kahn)
    while ready := {i for i in left if not set(by_id[i]["depends_on"]) & left}:
        left -= ready
    if left:
        _fail("plan", f"specialist job dependency cycle among {sorted(left)}")


def validate_plan(plan, brief: dict, checks: set[str]) -> dict:
    migrate(plan, "plan", 3)
    _schema(plan, "plan", "plan-v3.schema.json")
    if plan["run_id"] != brief["run_id"] or plan["brief_version"] != brief["brief_version"]:
        _fail("plan", "run_id/brief_version do not match the brief")
    if plan["routing_ref"] != f"routing-v{plan['plan_version']}.json":
        _fail("plan", f"routing_ref must be routing-v{plan['plan_version']}.json")
    if plan["review_policy_ref"] != f"review-policy-v{plan['plan_version']}.json":
        _fail("plan", f"review_policy_ref must be review-policy-v{plan['plan_version']}.json")
    mode = plan["mode"]
    if mode not in MVP_MODES:
        _fail("plan", f"mode {mode!r} is not supported (supported: {list(MVP_MODES)})")

    tasks = plan["tasks"]
    task_ids = [t["task_id"] for t in tasks]
    if dup := _dupes(task_ids):
        _fail("plan", f"duplicate task ids: {dup}")
    _check_specialist_jobs(plan["specialist_jobs"], set(task_ids))
    if dup := _dupes(s["slot_id"] for s in plan["review_slots"]):
        _fail("plan", f"duplicate review slot ids: {dup}")

    owners = [t["owner"] for t in tasks]
    integ = plan["integration"]["owner"]
    if mode in SINGLE_LEAD_MODES:
        lead = SINGLE_LEAD_MODES[mode]
        if owners != [lead]:
            _fail("plan", f"mode {mode} needs exactly one main task owned by {lead}")
        if integ != lead:
            _fail("plan", f"mode {mode}: integration owner must be {lead}")
    elif sorted(owners) != sorted(LEADS):
        _fail("plan", "mode parallel needs one main task per lead (claude and codex)")

    for t in tasks:
        if t["reviewer"] == t["owner"]:
            _fail("plan", f"{t['task_id']}: reviewer must differ from owner (independent review)")

    owner_of = {t["task_id"]: t["owner"] for t in tasks}
    for s in plan["review_slots"]:
        if s["level"] not in MODE_LEVELS[s["mode"]]:
            _fail("plan", f"{s['slot_id']}: a {s['mode']} review runs at {list(MODE_LEVELS[s['mode']])}, "
                          f"not {s['level']}")
        if problem := phase_problem(s["phases"]):
            _fail("plan", f"{s['slot_id']}: {problem}")
        if s["scope_id"] not in owner_of:
            _fail("plan", f"{s['slot_id']}: unknown scope_id {s['scope_id']!r}")
        if s["reviewer"] == owner_of[s["scope_id"]]:
            _fail("plan", f"{s['slot_id']}: reviewer must differ from the owner of {s['scope_id']}")
    for t in tasks:
        if not any(s["required"] and s["scope_id"] == t["task_id"] for s in plan["review_slots"]):
            _fail("plan", f"{t['task_id']} has no required counterpart review slot")

    ac_ids = {a["id"] for a in brief["acceptance"]}
    used = {c for t in tasks for c in t["criteria"]}
    if unknown := sorted(used - ac_ids):
        _fail("plan", f"criteria reference unknown acceptance ids: {unknown}")
    if missing := sorted(ac_ids - used):
        _fail("plan", f"acceptance criteria not covered by any task: {missing}", missing=missing)

    owned = [(t["task_id"], _check_path(p)) for t in tasks for p in t["owned_paths"]]
    owned += [("integration", _check_path(p)) for p in plan["integration"]["owned_paths"]]
    for i, (oa, pa) in enumerate(owned):
        for ob, pb in owned[i + 1:]:
            if oa != ob and _overlap(pa, pb):
                _fail("plan", f"owned_paths overlap: {oa}:{pa} and {ob}:{pb}")

    if unregistered := sorted(set(plan["integration"]["checks"]) - checks):
        _fail("plan", f"checks not registered in orchestration/config.toml: {unregistered}")

    b = plan["budget"]
    # every phase of every required slot is a call (reviews.calls_per_round): fail at submit, not after the lead
    per_round = max(2 if mode == "parallel" else 1,
                    sum(len(s["phases"]) for s in plan["review_slots"] if s["required"]))
    if b["max_review_calls"] < b["max_review_rounds"] * per_round:
        _fail("plan", f"budget: max_review_calls must be >= {per_round} per review round "
                      f"(every phase of every required review slot)")
    return plan
