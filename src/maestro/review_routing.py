"""Risk-based review routing (spec §2.5, §4.10): `orchestration/review-policy.yaml`, its frozen
per-plan copy `review-policy-vN.json`, and the phases of every required review slot:
initial -> reveal -> reconciliation.

Policy file (strict: an unknown key or a wrong type is refused):

    schema_version: 1
    default_class: routine              # applies to every task
    classes:
      routine:
        min_slots:                      # each: a required counterpart slot with this mode and
          - {mode: independent, phases: [initial]}   # at least these phases
        isolation: materialized_packet  # the only isolation the runtime implements
        reveal: after_all_initial       # the only reveal condition the runtime implements
        focus:                          # optional (ADR-0023): what the reviewer checks in addition,
          - "data leakage between train and test"   # at most 12 lines of at most 300 characters; frozen
                                        # per task at submit (mode C: the integrator's task gets all)
    rules:                              # optional: a task whose owned paths overlap `paths`
      - {paths: [src/auth/], class: security}   # also gets that class's minimum

No file -> a built-in default with only the always-required independent review. A plan that
schedules less than its tasks' classes require is refused at submit (no silent weakening). Each
minimum slot of a class needs its own plan slot, and the counterpart independent [initial] review
is a floor no policy can remove. Paths are matched in spec.norm_path form, and a task's scope
includes the integration paths when its owner integrates. Duplicate YAML keys are refused.

Phases. Initial jobs of every required slot start together and see no other review. Once every
initial result of the round is stored (its sha256 is recorded in the artifacts table), they are
sealed in a `review_phase_started` event and the reveal jobs start: each sees its own slot's
initial result only. Reconciliation starts after every reveal and sees all results of its scope.
Reveal/reconciliation output classifies each earlier finding (`verdicts`, with grounds) and may
add new findings; it can never replace an earlier record (those files are write-once).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from . import MaestroError
from . import store
from .artifacts import canonical_json, sha256
from .spec import MODE_LEVELS, PHASES, _overlap, phase_problem

POLICY_PATH = Path("orchestration/review-policy.yaml")
ISOLATION = ("materialized_packet",)
REVEAL = ("after_all_initial",)
VERDICTS = ("confirmed", "retracted", "context_missing", "needs_evidence")
FINDINGS_SCHEMA = Path(__file__).resolve().parent / "schemas" / "review-findings-v2.schema.json"  # document reviews: v1
VERDICTS_SCHEMA = Path(__file__).resolve().parent / "schemas" / "review-verdicts-v2.schema.json"
MISSING_EVIDENCE = "missing_evidence"  # a finding's `kind` (ADR-0027); the other is `defect`, also when a record has none
DEFAULT_POLICY = {"schema_version": 1, "default_class": "routine",
                  "classes": {"routine": {"min_slots": [{"mode": "independent", "phases": ["initial"]}],
                                          "isolation": "materialized_packet", "reveal": "after_all_initial"}},
                  "rules": []}
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
MAX_SLOTS = 64  # per class minimum and per task's plan slots
MAX_FOCUS, MAX_FOCUS_LEN = 12, 300  # a class's focus lines (ADR-0023)
MAX_TASK_FOCUS = 24                 # distinct focus lines one task's reviewers get


def _one_line(f: str) -> bool:
    try:
        f.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return bool(f.strip()) and len(f) <= MAX_FOCUS_LEN and "\0" not in f and f.splitlines() == [f]


# --- policy ------------------------------------------------------------------------------------

def _bad(msg: str):
    raise MaestroError(f"review-policy.yaml: {msg}", code="invalid_review_policy")


def _keys(obj, where: str, required, optional=()) -> None:
    if not isinstance(obj, dict):
        _bad(f"{where} must be a mapping")
    if unknown := sorted(set(obj) - set(required) - set(optional), key=str):
        _bad(f"{where}: unknown keys {unknown}")
    if missing := sorted(set(required) - set(obj)):
        _bad(f"{where}: missing keys {missing}")


def _str(v, where: str, allowed) -> str:
    if not isinstance(v, str) or v not in allowed:
        _bad(f"{where} must be one of {list(allowed)}")
    return v


def _strs(v, where: str, nonempty=True) -> list:
    if not isinstance(v, list) or (nonempty and not v) or not all(isinstance(x, str) and x for x in v):
        _bad(f"{where} must be a {'non-empty ' if nonempty else ''}list of non-empty strings")
    return v


def validate_policy(doc) -> dict:
    _keys(doc, "top level", ("schema_version", "default_class", "classes"), ("rules",))
    if type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
        _bad("schema_version must be the integer 1")
    classes = doc["classes"]
    if not isinstance(classes, dict) or not classes:
        _bad("classes must be a non-empty mapping")
    for name, c in classes.items():
        if not isinstance(name, str) or not _NAME.match(name):
            _bad(f"class name {name!r} must match {_NAME.pattern}")
        where = f"classes.{name}"
        _keys(c, where, ("min_slots", "isolation", "reveal"), ("focus",))
        if "focus" in c:
            focus = _strs(c["focus"], f"{where}.focus")
            if len(focus) > MAX_FOCUS or not all(_one_line(f) for f in focus):
                _bad(f"{where}.focus: at most {MAX_FOCUS} non-empty single lines of at most {MAX_FOCUS_LEN} characters"
                     " (no NUL, no line or paragraph separator)")
        if not isinstance(c["min_slots"], list) or not c["min_slots"]:
            _bad(f"{where}.min_slots must be a non-empty list")
        if len(c["min_slots"]) > MAX_SLOTS:
            _bad(f"{where}.min_slots has {len(c['min_slots'])} entries; at most {MAX_SLOTS}")
        for i, s in enumerate(c["min_slots"]):
            _keys(s, f"{where}.min_slots[{i}]", ("mode", "phases"))
            _str(s["mode"], f"{where}.min_slots[{i}].mode", MODE_LEVELS)
            if problem := phase_problem(_strs(s["phases"], f"{where}.min_slots[{i}].phases")):
                _bad(f"{where}.min_slots[{i}]: {problem}")
        _str(c["isolation"], f"{where}.isolation", ISOLATION)  # the only ones implemented
        _str(c["reveal"], f"{where}.reveal", REVEAL)
    if not isinstance(doc["default_class"], str) or doc["default_class"] not in classes:
        _bad(f"default_class {doc['default_class']!r} is not a class")
    rules = doc.get("rules", [])
    if not isinstance(rules, list):
        _bad("rules must be a list")
    for i, r in enumerate(rules):
        _keys(r, f"rules[{i}]", ("paths", "class"))
        _strs(r["paths"], f"rules[{i}].paths")
        if not isinstance(r["class"], str) or r["class"] not in classes:
            _bad(f"rules[{i}].class {r['class']!r} is not a class")
    return {**doc, "rules": rules}


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with a repeated explicit key (safe_load keeps the last one,
    which could silently replace a stronger requirement). Merge keys (`<<`) are flattened first;
    an explicit key may override a merged one, as in YAML."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            self._unique(node)
            self.flatten_mapping(node)
        return super().construct_mapping(node, deep)

    def _unique(self, node) -> None:
        """Explicit keys of `node` and, recursively, of every merge source (inline ones are never
        constructed as mappings of their own, so they are checked here)."""
        keys = []
        for key_node, value in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                for src in value.value if isinstance(value, yaml.SequenceNode) else [value]:
                    if isinstance(src, yaml.MappingNode):
                        self._unique(src)
                continue
            key = self.construct_object(key_node, deep=True)
            if key in keys:
                raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
            keys.append(key)


FLOOR = {"mode": "independent", "phases": ["initial"]}   # spec 2.5: always required, per task


def _covers(minimum: list[dict], slots: list[dict]) -> bool:
    """Every minimum entry matched by its own distinct slot: bipartite matching by augmenting paths
    (breadth-first, no recursion; polynomial, both sides capped at MAX_SLOTS)."""
    fits = [[j for j, s in enumerate(slots) if s["mode"] == m["mode"] and set(m["phases"]) <= set(s["phases"])]
            for m in minimum]
    owner, slot_of = {}, {}  # slot index -> minimum index, and back
    for i in range(len(minimum)):
        prev, frontier, end = {}, [i], None
        while frontier and end is None:
            nxt = []
            for a in frontier:
                for j in fits[a]:
                    if j not in prev:
                        prev[j] = a
                        if j not in owner:
                            end = j
                            break
                        nxt.append(owner[j])
                if end is not None:
                    break
            frontier = nxt
        if end is None:
            return False
        while end is not None:  # flip the path back to i
            a = prev[end]
            freed = slot_of.get(a)
            owner[end], slot_of[a] = a, end
            end = freed
    return True


def load(root: Path) -> tuple[dict, str, str | None]:
    """(policy, source, source sha256). Read from the working tree at submit, like models.yaml."""
    path = root / POLICY_PATH
    if not path.is_file():
        return json.loads(json.dumps(DEFAULT_POLICY)), "builtin-default", None
    data = path.read_bytes()
    try:
        doc = yaml.load(data, Loader=_UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except (yaml.YAMLError, ValueError, TypeError, OverflowError, RecursionError) as e:
        _bad(f"not valid YAML: {type(e).__name__}: {e}")
    return validate_policy(doc), str(POLICY_PATH), sha256(data)


def snapshot(root: Path, plan: dict) -> dict:
    """The frozen `review-policy-vN.json`: the policy, its hash and each task's risk classes.
    Refuses a plan whose required slots are weaker than its tasks' classes require."""
    policy, source, source_sha = load(root)
    classes = {}
    for t in plan["tasks"]:
        # the integrator's paths are its own task's scope (reviews.scope_paths): classified like any other
        scope = t["owned_paths"] + (plan["integration"]["owned_paths"]
                                    if plan["integration"]["owner"] == t["owner"] else [])
        cls = [policy["default_class"]]
        for r in policy["rules"]:
            if r["class"] not in cls and any(_overlap(p, q) for p in r["paths"] for q in scope):
                cls.append(r["class"])
        classes[t["task_id"]] = cls
        mine = [s for s in plan["review_slots"]
                if s["required"] and s["scope_id"] == t["task_id"] and s["reviewer"] != t["owner"]]
        if len(mine) > MAX_SLOTS:
            raise MaestroError(f"plan: {t['task_id']} has {len(mine)} required slots; at most {MAX_SLOTS}",
                               code="invalid_plan", task_id=t["task_id"])
        for c, minimum in [("floor", [FLOOR])] + [(c, policy["classes"][c]["min_slots"]) for c in cls]:
            if not _covers(minimum, mine):
                need = ", ".join(f"{m['mode']} {m['phases']}" for m in minimum)
                raise MaestroError(
                    f"plan: {t['task_id']} (risk class {c!r}) needs a distinct required counterpart slot for each "
                    f"of: {need}; a plan may not weaken the review policy (the counterpart independent review "
                    "is always required)", code="invalid_plan", task_id=t["task_id"], risk_class=c, minimum=minimum)
    task_focus = _task_focus(root, policy, plan, classes)
    return {"schema_version": 1, "run_id": plan["run_id"], "plan_version": plan["plan_version"],
            "source": source, "source_sha256": source_sha, "policy": policy,
            "policy_hash": sha256(canonical_json(policy)), "task_classes": classes,
            **({"task_focus": task_focus} if any(task_focus.values()) else {})}


def focus(frozen: dict, scope_id: str) -> list[str]:
    """The focus lines frozen for a scope (a task id) at submit; [] for none."""
    return frozen.get("task_focus", {}).get(scope_id, [])


def _task_focus(root: Path, policy: dict, plan: dict, classes: dict) -> dict:
    """{task id: focus lines} of each task's classes, in class order, first occurrence kept. In mode C the
    integrator's task reviews the merged changes of every task, so it gets every task's classes. Refuses a
    task with more than MAX_TASK_FOCUS lines or a line that matches a secret pattern or canary."""
    from . import packets  # late: packets imports modules that import this one
    canaries = packets.load_config(root)["canaries"]
    every = [c for cs in classes.values() for c in cs]
    out = {}
    for t in plan["tasks"]:
        tid = t["task_id"]
        cls = classes[tid] + (every if plan["mode"] == "parallel" and t["owner"] == plan["integration"]["owner"] else [])
        lines = []
        for c in cls:
            for f in policy["classes"][c].get("focus", []):
                if f not in lines:
                    lines.append(f)
        if len(lines) > MAX_TASK_FOCUS:
            raise MaestroError(f"plan: {tid} gets {len(lines)} review focus lines from its risk classes; at most "
                               f"{MAX_TASK_FOCUS}", code="invalid_plan", task_id=tid)
        if any(packets.has_secret(f, canaries) for f in lines):
            _bad(f"a focus line of a class of {tid} matches a secret pattern or canary")
        out[tid] = lines
    return out


# --- phases ------------------------------------------------------------------------------------

def required_slots(plan: dict) -> list[dict]:
    return [s for s in plan["review_slots"] if s["required"]]


def phase_level(slot: dict, phase: str) -> str:
    """initial: the slot's level (blind -> L0); reveal: L2 (L3 if the slot is L3); reconciliation: L3."""
    if phase == "initial":
        return "L0" if slot["mode"] == "blind" else slot["level"]
    if phase == "reveal":
        return "L3" if slot["level"] == "L3" else "L2"
    return "L3"


def next_phase(plan: dict, jobs) -> tuple[str, list[dict]] | None:
    """The earliest later phase some required slot still lacks a job for, with those slots."""
    have = {(j["review_slot_id"], j["phase"]) for j in jobs}
    for phase in PHASES[1:]:
        need = [s for s in required_slots(plan) if phase in s["phases"] and (s["slot_id"], phase) not in have]
        if need:
            return phase, need
    return None


def prior_jobs(slot: dict, phase: str, jobs) -> list:
    """The stored results a phase job may see: reveal -> its own slot's initial result;
    reconciliation -> every initial/reveal result of its scope. Initial jobs see none."""
    if phase == "initial":
        return []
    if phase == "reveal":
        return [j for j in jobs if j["review_slot_id"] == slot["slot_id"] and j["phase"] == "initial"]
    return [j for j in jobs if j["scope_id"] == slot["scope_id"] and j["phase"] in ("initial", "reveal")]


def gate(plan: dict, jobs, phase: str) -> dict:
    """Every earlier phase of every required slot of the round is done and its result recorded.
    Returns {job_id: sha256} of those results (the sealed set); raises otherwise."""
    earlier = PHASES[:PHASES.index(phase)]
    done = {(j["review_slot_id"], j["phase"]): j for j in jobs if j["state"] == "done"}
    missing = [f"{s['slot_id']}/{p}" for s in required_slots(plan) for p in s["phases"]
               if p in earlier and (s["slot_id"], p) not in done]
    if missing:
        raise MaestroError(f"{phase} needs every earlier result first; missing {missing}",
                           code="initial_missing" if phase == "reveal" else "phase_missing", missing=missing)
    return {j["job_id"]: j["result_ref"] for j in done.values() if j["phase"] in earlier}


def _ref(job, finding_id: str) -> str:
    return f"{job['review_slot_id']}/{job['phase']}/{finding_id}"


def prior_material(conn, root: Path, run_id: str, prior) -> tuple[list, dict]:
    """(packet `prior_reviews` entries, {job_id: sha256}); every record is read once through its
    recorded hash (reviews._result), so a changed or redirected record blocks instead of being shown."""
    from .reviews import _result  # late: reviews imports this module
    texts, hashes = [], {}
    for j in prior:
        doc = _result(conn, root, j)
        hashes[j["job_id"]] = store.artifact_sha(conn, run_id, j["result_ref"])
        texts.append({"job_id": j["job_id"], "name": f"{j['review_slot_id']}-{j['phase']}.json", "content": json.dumps(
            {"job_id": j["job_id"], "slot_id": j["review_slot_id"], "phase": j["phase"], "reviewer": j["reviewer"],
             "result_sha256": hashes[j["job_id"]],
             "findings": [{**f, "ref": _ref(j, f["id"])} for f in doc["findings"]],
             "verdicts": doc.get("verdicts", [])}, indent=2, ensure_ascii=False) + "\n"})
    return texts, hashes


def check_isolation(packet: dict, phase: str, prior) -> None:
    """The packet carries exactly the review records its phase may see (and none for initial)."""
    seen = sorted(i["ref"] for i in packet["items"] if i["path"].startswith("prior-reviews/"))
    allowed = sorted(f"review:{j['job_id']}" for j in prior)
    if seen != allowed:
        raise MaestroError(f"{phase} packet review records {seen} differ from the allowed {allowed}",
                           code="isolation_violation", phase=phase)


def check_verdicts(packet: dict, payload: dict) -> tuple[str | None, dict]:
    """Validate a reveal/reconciliation result against exactly the records sealed in its packet
    (the packet is hash-checked; job rows and result files are not consulted again). Returns
    (problem or None, {job_id: sha256} of those records)."""
    shown = [json.loads(i["content"]) for i in packet["items"] if i["path"].startswith("prior-reviews/")]
    if not shown:  # reveal/reconciliation always judge sealed records; none means a wrong packet
        return "no sealed earlier records in the packet", {}
    hashes = {r["job_id"]: r["result_sha256"] for r in shown}
    old = {f["ref"]: f["id"] for r in shown for f in r["findings"]}
    refs = [v["ref"] for v in payload.get("verdicts", [])]
    if dup := sorted({r for r in refs if refs.count(r) > 1}):
        return f"two verdicts for {dup}", hashes
    if unknown := sorted(set(refs) - set(old)):
        return f"verdicts for unknown findings {unknown}", hashes
    if missing := sorted(set(old) - set(refs)):
        return f"every earlier finding needs a verdict; missing {missing}", hashes
    if redefined := sorted({f["id"] for f in payload["findings"]} & set(old.values())):
        return (f"new findings may not reuse earlier finding ids {redefined}: earlier records are "
                "immutable, classify them with a verdict instead"), hashes
    return None, hashes
