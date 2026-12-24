"""Reading a document too long for the prompt (architecture.md §7.6).

A model points at numbered passages and kbforge copies them, so an extract is
always the document's own words. What it pointed at is cached per topic in
`mirror/_extracts/`: a new document costs one call, not a re-read of them all.

Unlike the other sidecars this is written as soon as it is known, by the
synthesizer: it is keyed by content and says nothing about the bundle, and a run
that fails at the last document must not pay for the others again."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from kbforge.grounding import write_atomic
from kbforge.mirror import slot_key

EXTRACTS_DIR = "_extracts"
"""A subdirectory: `load_all` globs `mirror/*.json`."""

PASSAGE = 400
GAP = "\n[…]\n"

Span = tuple[int, int]
"""Character offsets into a document's text."""


def passages(text: str) -> list[Span]:
    """Every non-blank line, and long lines in parts of at most `PASSAGE`
    characters, cut after a sentence where there is one."""
    spans: list[Span] = []
    for line in re.finditer(r"[^\n]+", text):
        start, end = line.start(), line.end()
        while start < end:
            stop = end
            if end - start > PASSAGE:
                ends = re.finditer(r"[.!?;]\s+", text[start : start + PASSAGE])
                stop = start + max((m.end() for m in ends), default=PASSAGE)
            if text[start:stop].strip():
                spans.append((start, stop))
            start = stop
    return spans


def windows(spans: list[Span], size: int) -> list[range]:
    """Consecutive passages, grouped to fit `size` characters per call, the number
    each is shown with included."""
    out: list[range] = []
    first = used = 0
    for i, (a, b) in enumerate(spans):
        need = b - a + len(f"[{i + 1}] \n")
        if i > first and used + need > size:
            out.append(range(first, i))
            first, used = i, 0
        used += need
    if spans:
        out.append(range(first, len(spans)))
    return out


def shares(demands: list[int], budget: int) -> list[int]:
    """Split `budget`: whoever needs less than an equal share gets what they
    need, and the rest is split among the others."""
    out = [0] * len(demands)
    for left, i in enumerate(sorted(range(len(demands)), key=demands.__getitem__)):
        out[i] = min(demands[i], budget // (len(demands) - left))
        budget -= out[i]
    return out


def disjoint(picks: list[Span]) -> list[Span]:
    """`picks` without what an earlier one already covers, so a passage picked
    twice is paid for once."""
    out: list[Span] = []
    for pick in picks:
        free = [pick]
        for a, b in out:
            free = [
                part
                for start, end in free
                for part in ((start, min(end, a)), (max(start, b), end))
                if part[0] < part[1]
            ]
        out += free
    return out


def excerpt(text: str, picks: list[Span], budget: int) -> tuple[str, int]:
    """The picked passages in document order, best first when they do not all
    fit, and how many picked characters were left out."""
    kept: list[Span] = []
    omitted = 0
    for start, end in picks:
        stop = min(end, start + budget)
        if stop > start:
            kept.append((start, stop))
        budget -= stop - start
        omitted += end - stop
    merged: list[Span] = []
    for start, end in sorted(kept):
        if merged and not text[merged[-1][1] : start].strip():
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return GAP.join(text[a:b].strip("\n") for a, b in merged), omitted


class Extract(BaseModel):
    content_hash: str
    picks: list[Span] = Field(default_factory=list)
    """Most relevant first."""


class _Record(BaseModel):
    brief: str
    documents: dict[str, Extract]


def _path(mirror: Path, topic_id: str) -> Path:
    return mirror / EXTRACTS_DIR / f"{slot_key(topic_id)}.json"


def read_extracts(mirror: Path, topic_id: str, brief: str) -> dict[str, Extract]:
    """What was read for this exact brief; an unreadable record is a miss."""
    try:
        raw = json.loads(_path(mirror, topic_id).read_text("utf-8"))
        record = _Record.model_validate(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
        return {}
    return record.documents if record.brief == brief else {}


def write_extracts(
    mirror: Path, topic_id: str, brief: str, documents: dict[str, Extract]
) -> None:
    record = _Record(brief=brief, documents=documents)
    write_atomic(_path(mirror, topic_id), record.model_dump())


def delete_extracts(mirror: Path, topic_id: str) -> None:
    _path(mirror, topic_id).unlink(missing_ok=True)
