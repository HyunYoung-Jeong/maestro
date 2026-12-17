"""Semantic memory providers for Maestro (M1: FileMemoryProvider, M2: HierarchicalMemoryProvider)."""

from .file_provider import FileMemoryProvider, sections
from .git_source import GitSourceError, catalog_from_docs

__all__ = ["FileMemoryProvider", "GitSourceError", "HierarchicalMemoryProvider", "TreeError", "catalog_from_docs",
           "sections", "validate_tree"]
_TREE_NAMES = ("HierarchicalMemoryProvider", "TreeError", "validate_tree")


def __getattr__(name):
    # lazy: a File-only setup keeps working even if the tree module fails to import
    if name in _TREE_NAMES:
        from . import hierarchical_provider
        return getattr(hierarchical_provider, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
