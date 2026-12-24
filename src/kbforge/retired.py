"""`<state>/retired.json`: documents `reset` forgot, by source name, so the next
run can remove their concepts if the source has moved to another system
(architecture.md §7.5).

This is not absence implying deletion: every id was recorded as published for
this source, a person changed the config and ran `reset`, and a person merges
the result."""

from __future__ import annotations

from collections.abc import Container, Iterable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter

from kbforge.atomic import write_text_atomic

FILE = "retired.json"


class Retired(BaseModel):
    """What one reset forgot."""

    model_config = ConfigDict(extra="forbid")

    systems: list[str]
    doc_ids: list[str]
    settled: bool = False
    """Its removals were published. Kept, not deleted, so `reset` and `redo` can
    bring them back if that request is closed unmerged."""


_RECORDS = TypeAdapter(dict[str, list[Retired]])


def read_retired(state: Path) -> dict[str, list[Retired]]:
    try:
        raw = (Path(state) / FILE).read_bytes()
    except FileNotFoundError:
        return {}
    return _RECORDS.validate_json(raw)


def write_retired(state: Path, records: dict[str, list[Retired]]) -> None:
    kept = {name: found for name, found in records.items() if found}
    data = _RECORDS.dump_json(kept, indent=2).decode("utf-8")
    write_text_atomic(Path(state) / FILE, data + "\n")


def reopen(records: Iterable[Retired]) -> list[Retired]:
    return [r.model_copy(update={"settled": False}) for r in records]


def retire(
    old: list[Retired], systems: Iterable[str], doc_ids: Iterable[str]
) -> list[Retired]:
    """The records after a reset that forgot `doc_ids`. Earlier ones are open
    again: a reset proposes everything anew, removals included."""
    systems, forgotten = sorted(set(systems)), set(doc_ids)
    records = reopen(old)
    if not forgotten:
        return records
    for record in records:
        if record.systems == systems:  # an interrupted reset, run again
            forgotten.update(record.doc_ids)
    return [
        *(r for r in records if r.systems != systems),
        Retired(systems=systems, doc_ids=sorted(forgotten)),
    ]


def removable(
    records: Iterable[Retired], reported: frozenset[str], live: Container[str]
) -> list[str]:
    """The doc_ids whose concepts this run should remove. Only a complete move
    counts, by the rule `[source-system-changed]` uses: a fetch that reports
    nothing proves nothing, and one that still reports an old system has not
    left it. A document in `live` belongs to whoever has the system now."""
    if not reported:
        return []
    return sorted(
        {
            doc_id
            for record in records
            if not record.settled and reported.isdisjoint(record.systems)
            for doc_id in record.doc_ids
            if doc_id not in live
        }
    )


def after_run(
    records: list[Retired], reported: frozenset[str], *, removed: bool
) -> list[Retired]:
    """The records after a run that ended well. One whose system is still
    fetched was an ordinary reset, and is dropped."""
    if not reported:
        return records
    return [
        r.model_copy(update={"settled": True}) if removed else r
        for r in records
        if reported.isdisjoint(r.systems)
    ]
