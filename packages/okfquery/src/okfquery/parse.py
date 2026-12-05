"""Pure frontmatter parsing for OKF v0.3 concept documents.

No filesystem, no clock, no DuckDB: text in, a `Concept` and its `Problem`s out.
That purity is why every row of the problem ladder is testable from a string
literal.

This module reads as an OKF *consumer*, not as kbforge's gate. kbforge's §4.4
laws require `title`, `description`, `generated` and `sources` of every concept
it emits; OKF v0.3 requires only `type` (§4.1), and "a concept that has only
`type` is fully conformant". A reader that enforced kbforge's laws would reject
every bundle another producer wrote, so it does not.

Nor does it reuse kbforge's `validate._parse_frontmatter`, which collapses
no-fence, unterminated-fence and broken-YAML alike to `{}` -- correct for a gate,
which fails either way. Here *which* one occurred is the finding: a missing fence
is a file that is not a concept (§3.2), broken YAML makes the bundle
non-conformant (§11.1), an unterminated fence is a truncated write. Do not "fix"
this duplication by importing kbforge's version."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import yaml

from okfquery.links import body_links

RESERVED = frozenset({"index.md", "log.md"})
"""OKF §3.1: never concepts, at any level, whatever frontmatter they hold."""

# The keys a concept row has a column for, or that are links rather than values.
# Everything else in the frontmatter is a facet. Mirrors kbforge's
# synthesize.OKF_OWNED except for `tags`: kbforge owns `tags` so only it writes
# the key, but to a reader `tags` is a filterable list like any facet
# (`okfquery index --group-by tags`, `okfquery related`).
OKF_OWNED = frozenset({"type", "title", "description", "generated", "sources", "links"})

ERRORS = frozenset(
    {
        "unterminated-frontmatter",
        "invalid-yaml",
        "frontmatter-not-mapping",
        "reserved-frontmatter",
    }
)
"""The problems that make a bundle non-conformant (§11.1): frontmatter that is
not a YAML mapping, and frontmatter in a reserved file where §8/§9 forbid it.
`check` fails on these; it does not check the rest of §8/§9 (date headings,
index sections). Every other problem is a warning: §11.2 has the consumer keep
the value, or ignore the entry, and carry on."""

# Path fields (§6.2) outside `sources`: a value, or a mapping holding `resource`.
_PATH_FIELDS = ("resource", "superseded_by", "computation")
_RESOURCE_HOLDERS = ("executor", "attester")

_FULL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# RFC 3339 `date-time`, with the offset optional so that a missing one is
# reported as such (naive-timestamp) rather than as an unreadable value.
_DATE_TIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})?$"
)


@dataclass(frozen=True)
class Problem:
    kind: str
    detail: str

    @property
    def severity(self) -> str:
        return "error" if self.kind in ERRORS else "warning"


@dataclass
class Concept:
    type: str | None = None
    title: str | None = None
    description: str | None = None
    generated_by: str | None = None
    generated_at: datetime | None = None
    facets: dict = field(default_factory=dict)
    body: str = ""
    # (ordinal in the file, entry): an ignored entry keeps its neighbours'
    # positions, because kbforge puts the owning anchor at 0.
    sources: list[tuple[int, dict]] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    """kbforge's own `links` key: bundle paths with no leading `/`."""
    body_links: list[str] = field(default_factory=list)
    path_fields: list[tuple[str, str]] = field(default_factory=list)
    """(field, value) for every path field (§6.2) with a string value."""
    fenced: bool = False
    problems: list[Problem] = field(default_factory=list)

    @property
    def is_concept(self) -> bool:
        """§3.2 rule 1: frontmatter with a non-empty `type`."""
        return bool(self.type)


def is_reserved(basename: str) -> bool:
    """§3.1: `index.md` and `log.md` are never concepts. kbforge's own gate
    checks a fenced one as if it were (a producer refusing to emit one is
    stricter than the spec, and fine); a consumer MUST NOT (§11.2)."""
    return basename in RESERVED


def split(content: str) -> tuple[str | None, str, Problem | None]:
    """(raw frontmatter, body, problem). Raw is None when there is none to parse.

    §4: the file starts with a line that is exactly `---`, and the block ends
    at the next such line."""
    text = content.removeprefix("﻿")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None, content, None
    for i, line in enumerate(lines[1:], start=1):
        if line.rstrip("\r\n") == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :]).lstrip("\n"), None
    return (
        None,
        content,
        Problem(
            "unterminated-frontmatter",
            "frontmatter fence is opened but never closed by a closing '---'",
        ),
    )


def load_mapping(raw: str) -> tuple[dict | None, Problem | None]:
    """The frontmatter as a mapping, or the §11.1 problem that stops it being one."""
    try:
        front = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        return None, Problem(
            "invalid-yaml", f"frontmatter is not valid YAML: {exc.__class__.__name__}"
        )
    if front is None:
        return {}, None
    if not isinstance(front, dict):
        return None, Problem(
            "frontmatter-not-mapping",
            f"frontmatter parses to {type(front).__name__}, not a mapping",
        )
    return front, None


def _absent(value: object) -> bool:
    """§11.2 rule 1: null, an empty string and an empty list are absent."""
    return value is None or value == "" or value == []


def timestamp(at: object, key: str, problems: list[Problem]) -> datetime | None:
    """A §5 timestamp as an aware datetime, or None (with a warning) when it is
    not one. Two forms are valid: a date-time with an offset, and a date only,
    which is the start of that day in UTC. YAML-native values are accepted."""
    if isinstance(at, datetime):
        parsed = at
    elif isinstance(at, date):
        return datetime(at.year, at.month, at.day, tzinfo=UTC)
    elif isinstance(at, str) and _FULL_DATE.match(at.strip()):
        day = date.fromisoformat(at.strip())
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    else:
        try:
            text = str(at).strip()
            if not _DATE_TIME.match(text):
                raise ValueError(text)
            parsed = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            problems.append(
                Problem("bad-timestamp", f"{key!r} {at!r} is not an RFC 3339 timestamp")
            )
            return None
    if parsed.utcoffset() is None:
        problems.append(
            Problem(
                "naive-timestamp",
                f"{key!r} {at!r} is a date-time without an offset, which §5 does "
                "not allow; read as UTC",
            )
        )
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _generated(block: object, out: Concept) -> None:
    if not isinstance(block, dict):
        out.problems.append(
            Problem(
                "bad-generated", f"'generated' is {type(block).__name__}, not a mapping"
            )
        )
        return
    by = block.get("by")
    if not isinstance(by, str) or not by:
        # §11.2 rule 3: an entry missing its REQUIRED key is ignored, whole.
        out.problems.append(
            Problem(
                "bad-generated",
                "'generated.by' is missing or empty; ignored 'generated'",
            )
        )
        return
    out.generated_by = by
    if not _absent(block.get("at")):
        out.generated_at = timestamp(block["at"], "generated.at", out.problems)


def _sources(raw: object, out: Concept) -> None:
    # §11.2 rule 2: one item is a list with one item.
    entries = [raw] if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        out.problems.append(
            Problem("bad-sources", f"'sources' is {type(raw).__name__}, not a list")
        )
        return
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            out.problems.append(
                Problem(
                    "bad-sources",
                    f"'sources' entry {i} is {type(entry).__name__}, not a mapping; "
                    "ignored",
                )
            )
            continue
        resource = entry.get("resource")
        if not isinstance(resource, str) or not resource:
            out.problems.append(
                Problem(
                    "bad-sources",
                    f"'sources' entry {i} has no 'resource' (§5.1 requires one); "
                    "ignored",
                )
            )
            continue
        out.sources.append(
            (
                i,
                {
                    "id": _str(entry.get("id")),
                    "resource": resource,
                    "content_hash": _str(entry.get("content_hash")),
                },
            )
        )
        out.path_fields.append(("sources", resource))


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _links(raw: object, out: Concept) -> None:
    if _absent(raw):
        return
    if not isinstance(raw, list):
        out.problems.append(
            Problem("bad-links", f"'links' is {type(raw).__name__}, not a list")
        )
        return
    for entry in raw:
        if isinstance(entry, str):
            out.links.append(entry)
        else:
            out.problems.append(
                Problem("bad-links", f"'links' entry {entry!r} is not a string")
            )


def _path_fields(front: dict, out: Concept) -> None:
    for key in _PATH_FIELDS:
        if isinstance(value := front.get(key), str) and value:
            out.path_fields.append((key, value))
    for key in _RESOURCE_HOLDERS:
        holder = front.get(key)
        if isinstance(holder, dict) and isinstance(
            value := holder.get("resource"), str
        ):
            if value:
                out.path_fields.append((key, value))


def _facets(front: dict) -> dict:
    """Frontmatter keys OKF does not own. Mirrors synthesize._facets on the emit
    side: scalars and scalar lists only, so a nested mapping never lands in a
    column typed for values."""
    scalar = (str, int, float, bool)

    def ok(v: object) -> bool:
        if isinstance(v, scalar):
            return True
        return isinstance(v, list) and all(isinstance(i, scalar) for i in v)

    return {k: v for k, v in front.items() if k not in OKF_OWNED and ok(v)}


def parse(content: str) -> Concept:
    """One `.md` file's text into a `Concept` plus the problems it carries.

    Never raises. Whether the result is a concept is `is_concept` (§3.2): a
    file with no fence is silently not one (a README, say), and a fenced file
    without a `type` is not one either, with a warning. A file whose
    frontmatter cannot be read is not one, with an error -- dropping it
    silently would hide exactly the files most likely to be wrong."""
    out = Concept()
    raw, body, problem = split(content)
    out.body = body
    out.fenced = raw is not None or problem is not None
    if problem is not None:
        out.problems.append(problem)
        return out
    if raw is None:
        return out
    front, problem = load_mapping(raw)
    if problem is not None or front is None:
        out.problems.append(problem or Problem("invalid-yaml", "unreadable"))
        return out

    type_ = front.get("type")
    out.type = type_.strip() if isinstance(type_, str) and type_.strip() else None
    if out.type is None:
        out.problems.append(
            Problem(
                "no-type",
                "frontmatter has no non-empty 'type', so this is not a concept "
                "(§3.2); skipped",
            )
        )
        return out

    for key in ("title", "description"):
        value = front.get(key)
        setattr(out, key, value if isinstance(value, str) and value else None)
    out.facets = _facets(front)
    if not _absent(front.get("generated")):
        _generated(front["generated"], out)
    if not _absent(front.get("sources")):
        _sources(front["sources"], out)
    _links(front.get("links"), out)
    _path_fields(front, out)
    out.body_links = body_links(body)
    return out
