"""The bundle layout before kbforge 0.18.0, which left the system out of the
path (architecture.md §5.4).

Kept for one purpose: recognizing a published bundle that still has files at
the old paths. Nothing writes these paths any more."""

from __future__ import annotations

import posixpath
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from kbforge.synthesize import concept_path


def legacy_concept_path(doc_id: str) -> str:
    """Where a concept lived before the system was in its path."""
    _, _, native = doc_id.partition(":")
    stem = native.removesuffix(".md").strip("/")
    return f"concepts/{stem}/overview.md"


@dataclass(frozen=True)
class LayoutCheck:
    unmoved: list[str]
    """doc_ids published at the old path and not at the new one, sorted."""
    duplicated: list[str]
    """doc_ids published at both, sorted."""


def check_layout(
    doc_ids: Iterable[str], known: Iterable[str], published: Collection[str]
) -> LayoutCheck:
    """Which of `doc_ids` still have a file at the old path.

    An old path can be another concept's new one: `local_files:notes/a.md` lived
    where `notes:a.md` lives now. That file says nothing about the first
    document, so an old path that is the new path of any `known` id is skipped.
    Normalized before comparing, because publishers write normalized paths."""
    taken = {posixpath.normpath(concept_path(i)) for i in known}
    unmoved, duplicated = [], []
    for doc_id in sorted(set(doc_ids)):
        old = posixpath.normpath(legacy_concept_path(doc_id))
        if old not in published or old in taken:
            continue
        new = posixpath.normpath(concept_path(doc_id))
        (duplicated if new in published else unmoved).append(doc_id)
    return LayoutCheck(unmoved, duplicated)
