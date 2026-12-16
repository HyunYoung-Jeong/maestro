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
    return doc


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
            "fallback": spec.get("fallback") or [],
            "effort_map": entry.get("effort_map"),
            # null model_id = configuration incomplete: real calls for this role are blocked.
            "status": "configured" if entry["model_id"] else "unconfigured",
        }
    return out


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
