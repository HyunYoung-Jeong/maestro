"""CLI adapters. `ADAPTERS[role_cfg["adapter"]]` gives the module with review()/implement()."""

from . import antigravity, claude, codex
from .base import FAILURES, FINDINGS_SCHEMA, UNREPORTED, Budget, InvocationResult, role_config
from .fake import FakeAdapter

ADAPTERS = {"claude": claude, "codex": codex, "antigravity": antigravity}

__all__ = ["ADAPTERS", "FAILURES", "FINDINGS_SCHEMA", "UNREPORTED", "Budget", "FakeAdapter",
           "InvocationResult", "role_config"]
