"""The bundle layout before kbforge 0.18.0, which left the system out of the
path (architecture.md §5.4).

Kept for one purpose: recognizing a published bundle that still has files at
the old paths. Nothing writes these paths any more."""

from __future__ import annotations


def legacy_concept_path(doc_id: str) -> str:
    """Where a concept lived before the system was in its path."""
    _, _, native = doc_id.partition(":")
    stem = native.removesuffix(".md").strip("/")
    return f"concepts/{stem}/overview.md"
