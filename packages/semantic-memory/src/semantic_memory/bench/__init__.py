"""M5 memory comparison harness (ADR-0012 E1-E4). Local, offline, no models."""

from .corpus import build_repos, permitted, permitted_keys, record, ref_key, seed_provider, synthetic, validate_dataset
from .fixture import fixture
from .runner import LABEL, aggregate, markdown, percentile, provenance, query_metrics, run, run_dataset, write_report

__all__ = ["LABEL", "aggregate", "build_repos", "fixture", "markdown", "percentile", "provenance",
           "permitted", "permitted_keys", "query_metrics", "record", "ref_key", "run", "run_dataset", "seed_provider",
           "synthetic", "validate_dataset", "write_report"]
