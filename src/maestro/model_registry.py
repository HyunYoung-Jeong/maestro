"""Model registry (`orchestration/models.yaml`), registered checks
(`orchestration/config.toml`) and routing snapshots."""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

from . import MaestroError
from .artifacts import canonical_json, migrate, sha256

MODELS_PATH = Path("orchestration/models.yaml")
CONFIG_PATH = Path("orchestration/config.toml")
EFFORTS = {"low", "medium", "high", "extra"}


def _bad(msg: str):
    raise MaestroError(f"models.yaml: {msg}", code="invalid_models")


def load_models(root: Path) -> dict:
    path = root / MODELS_PATH
    if not path.is_file():
        raise MaestroError(f"{MODELS_PATH} not found", code="models_missing")
    try:
        doc = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError as e:
        _bad(f"not valid YAML: {e}")
    migrate(doc, "models.yaml", 1)
    registry, roles = doc.get("registry"), doc.get("roles")
    if not isinstance(registry, dict) or not isinstance(roles, dict):
        _bad("'registry' and 'roles' must be mappings")
    for key, entry in registry.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("adapter"), str):
            _bad(f"registry.{key} needs a string 'adapter'")
        if "model_id" not in entry or not (entry["model_id"] is None or isinstance(entry["model_id"], str)):
            _bad(f"registry.{key}.model_id must be a string or null")
        _check_effort_map(key, entry.get("effort_map"))
    for role, spec in roles.items():
        if not isinstance(spec, dict):
            _bad(f"roles.{role} must be a mapping")
        refs = [(f"roles.{role}", spec)] + [
            (f"roles.{role}.fallback[{i}]", fb) for i, fb in enumerate(spec.get("fallback") or [])]
        for where, item in refs:
            if not isinstance(item, dict) or item.get("model_ref") not in registry:
                _bad(f"{where}.model_ref must name a registry entry")
            if item.get("effort") not in EFFORTS:
                _bad(f"{where}.effort must be one of {sorted(EFFORTS)}")
    policy = doc.get("policy") or {}
    if not isinstance(policy, dict):
        _bad("'policy' must be a mapping")
    m = policy.get("max_attempts_per_job", 2)  # the primary plus at most one fallback, or one retry more
    if isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= 3:
        _bad("policy.max_attempts_per_job must be an integer from 1 to 3")
    if policy.get("allow_unverified_effort", False) is not False:  # an effort is used only as effort_map sets it
        _bad("policy.allow_unverified_effort must be false: Maestro never runs an unverified effort setting")
    return doc


def _check_effort_map(key: str, emap) -> None:
    """ADR-0001 C8: effort_map {<effort>: {flags: [name, value, ...]} | {model_id: str} | "unsupported"}.
    Values come only from config; which flags an adapter accepts is checked again at call time."""
    if emap is None:
        return
    if not isinstance(emap, dict):
        _bad(f"registry.{key}.effort_map must be a mapping")
    for effort, v in emap.items():
        where = f"registry.{key}.effort_map.{effort}"
        if effort not in EFFORTS:
            _bad(f"{where}: effort must be one of {sorted(EFFORTS)}")
        if v == "unsupported":
            continue
        if not isinstance(v, dict) or not v or set(v) - {"flags", "model_id"}:
            _bad(f"{where} must be 'unsupported' or a mapping with flags and/or model_id")
        flags = v.get("flags", [])
        if not isinstance(flags, list) or len(flags) % 2 or not all(isinstance(f, str) and f for f in flags):
            _bad(f"{where}.flags must be a list of [flag, value] string pairs")
        if "model_id" in v and not (isinstance(v["model_id"], str) and v["model_id"]):
            _bad(f"{where}.model_id must be a non-empty string")


def target(cfg: dict) -> dict:
    """The concrete model a role or fallback entry calls: what an approval is bound to (a later
    remap of the symbolic model_ref gives another target, so the approval no longer applies)."""
    return {"adapter": cfg.get("adapter"), "model_id": cfg.get("model_id"), "effort": cfg.get("effort"),
            "effort_entry": (cfg.get("effort_map") or {}).get(cfg.get("effort"))}


def real_status(model_id, effort: str, emap, adapter: str) -> str:
    """Whether a role may make a real call: configured | unconfigured: <why> | unsupported.
    Uses the same effort_map check (adapter flag allowlist) as the adapters at call time."""
    from .adapters.base import effort_problem
    if not model_id:
        return "unconfigured: model_id is null"
    entry = (emap or {}).get(effort)
    if entry == "unsupported":
        return "unsupported"
    problem = effort_problem(adapter, effort, entry)
    return f"unconfigured: {problem}" if problem else "configured"


def policy_hash(doc: dict) -> str:
    return sha256(canonical_json(doc))


def resolve_roles(doc: dict) -> dict:
    out = {}
    for role, spec in doc["roles"].items():
        entry = doc["registry"][spec["model_ref"]]
        out[role] = {
            "model_ref": spec["model_ref"],
            "adapter": entry["adapter"],
            "model_id": entry["model_id"],
            "effort": spec["effort"],
            "fallback": [_resolve_fallback(doc, fb) for fb in spec.get("fallback") or []],
            "effort_map": entry.get("effort_map"),
            # null model_id = configuration incomplete: real calls for this role are blocked.
            "status": "configured" if entry["model_id"] else "unconfigured",
            # a real call also needs an effort_map entry for this effort (ADR-0001 C8, ADR-0006)
            "real_status": real_status(entry["model_id"], spec["effort"], entry.get("effort_map"),
                                       entry["adapter"]),
        }
    return out


def _resolve_fallback(doc: dict, fb: dict) -> dict:
    """A fallback entry with its registry data, so the snapshot alone can run it (spec 2.3)."""
    entry = doc["registry"][fb["model_ref"]]
    return {"model_ref": fb["model_ref"], "effort": fb["effort"], "approval": fb.get("approval"),
            "adapter": entry["adapter"], "model_id": entry["model_id"], "effort_map": entry.get("effort_map"),
            "real_status": real_status(entry["model_id"], fb["effort"], entry.get("effort_map"), entry["adapter"])}


def snapshot(doc: dict, run_id: str, plan: dict | None = None) -> dict:
    snap = {
        "schema_version": 1,
        "run_id": run_id,
        "policy_hash": policy_hash(doc),
        "roles": resolve_roles(doc),
        "policy": doc.get("policy") or {},
    }
    if plan is not None:
        used = sorted({f"{t['owner']}_lead" for t in plan["tasks"]}
                      | {f"{t['reviewer']}_reviewer" for t in plan["tasks"]}
                      | {f"{s['reviewer']}_reviewer" for s in plan["review_slots"]})
        missing = [r for r in used if r not in snap["roles"]]
        if missing:
            raise MaestroError(f"plan needs roles missing from models.yaml: {missing}",
                               code="invalid_models", roles=missing)
        snap.update(plan_version=plan["plan_version"], brief_version=plan["brief_version"],
                    plan_roles=used, budget=plan["budget"])
    return snap


def registered_checks(root: Path) -> set[str]:
    """Check IDs are the keys of the `[checks]` table in orchestration/config.toml."""
    path = root / CONFIG_PATH
    if not path.is_file():
        return set()
    try:
        checks = tomllib.loads(path.read_text("utf-8")).get("checks", {})
    except tomllib.TOMLDecodeError as e:
        raise MaestroError(f"config.toml: {e}", code="invalid_config") from None
    return set(checks) if isinstance(checks, dict) else set()
