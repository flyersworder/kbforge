"""Cross-source grounding: which documents ground which, and whether that has
changed since the concept was last built (design note 2026-08-20).

Everything here is pure except the sidecar functions (`write_sidecar`,
`read_sidecar`, `delete_sidecar`, `has_sidecars`) and the first-seen functions
(`record_first_seen`, `load_first_seen`, `delete_first_seen`). Resolution lives
on this side of the seam, never in a synthesizer: a synthesizer that chose its
own sources would be choosing its own provenance."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from itertools import product
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from kbforge.atomic import write_text_atomic
from kbforge.mirror import slot_key
from kbforge.models import CanonicalDocument, resource_key
from kbforge.synthesize import concept_path
from kbforge.tagging import nfc, phrase_pattern, phrase_words, words

DEFAULT_MAX_GROUNDING_DOCS = 5


class RuleFor(BaseModel):
    """Which concepts a rule grounds. Keys present are AND-ed."""

    model_config = ConfigDict(extra="forbid")

    type: str | None = None
    system: str | None = None
    doc: list[str] | None = None


class RuleFrom(BaseModel):
    """Which documents may ground them."""

    model_config = ConfigDict(extra="forbid")

    system: str


class GroundingRule(BaseModel):
    """A templated grounding rule (design note 2026-09-18). `for`/`from` are
    Python keywords, hence the aliases."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    for_: RuleFor = Field(alias="for")
    from_: RuleFrom = Field(alias="from")
    match: list[str]
    newest: int = 3
    by: str | None = None


class GroundingConfig(BaseModel):
    """The operator subject map (§2.2). `extra="forbid"` so a typo'd key is an
    error rather than a silently empty map."""

    model_config = ConfigDict(extra="forbid")

    max_grounding_docs: int = DEFAULT_MAX_GROUNDING_DOCS
    grounding: dict[str, list[str]] = Field(default_factory=dict)
    rules: list[GroundingRule] = Field(default_factory=list)


def load_grounding(path: Path | None) -> GroundingConfig:
    if path is None:
        return GroundingConfig()
    raw = yaml.safe_load(path.read_text("utf-8")) or {}
    return GroundingConfig.model_validate(raw)


def is_qualified(value: str) -> bool:
    """A doc_id is `system:native_id` with both halves non-empty.

    Public because both declaration sites must agree on it: the subject map the
    CLI validates, and `grounded_by` as a connector reads it off a source
    document. Two copies of this rule would let the two sites accept different
    ids, and only one of them produces an operator-facing message."""
    system, sep, native = value.partition(":")
    return bool(sep and system and native)


# Plain `{name}` substitution, deliberately not str.format, which reads `{a.b}`
# as an attribute and `{a:{w}}` as a nested field (the kbforge-sql url_template
# lesson). One pattern serves validation and filling.
_FIELD = re.compile(r"\{([^{}]*)\}")


def template_fields(template: str) -> list[str] | None:
    """Placeholder names in a match phrase, or None if its braces don't pair
    up into `{name}` fields."""
    rest = _FIELD.sub("", template)
    if "{" in rest or "}" in rest:
        return None
    return _FIELD.findall(template)


def _values(owner: CanonicalDocument, name: str) -> list[str]:
    if name == "title":
        value: object = owner.title
    elif name == "native_id":
        value = owner.anchor.native_id
    else:
        value = owner.structured.get(name)
    entries = value if isinstance(value, list) else [value]
    texts = [
        str(v).strip()
        for v in entries
        if v is not None and not isinstance(v, (list, dict))
    ]
    return [t for t in texts if t]


def fills(template: str, owner: CanonicalDocument) -> list[str]:
    """The match phrases a template gives for `owner`: one, or one per entry when
    a `{field}` holds a list, so a topic brief can carry its own phrases. None at
    all when a field is missing or blank: matching an empty field would match
    everything, so the template is dropped for this owner only. The same when two
    of its fields hold several values: every combination would be a phrase, and
    each is searched for in every document."""
    values = {n: _values(owner, n) for n in _FIELD.findall(template)}
    if sum(len(v) > 1 for v in values.values()) > 1:
        return []
    phrases = [
        _FIELD.sub(lambda m, c=combination: c[m.group(1)], template)
        for combination in (
            dict(zip(values, chosen, strict=True))
            for chosen in product(*values.values())
        )
    ]
    return list(dict.fromkeys(p for p in phrases if p.strip()))


def _applies(rule: GroundingRule, owner: CanonicalDocument) -> bool:
    scope = rule.for_
    kind = str(owner.structured.get("type") or "concept")
    if scope.type is not None and kind != scope.type:
        return False
    if scope.system is not None and owner.anchor.system != scope.system:
        return False
    return scope.doc is None or owner.doc_id in scope.doc


def _as_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    # Naive is taken as UTC: the one assumption needed to order it against an
    # aware value, and the convention kbforge-sql's canonical form documents.
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class MatchIndex:
    """Which documents can hold a phrase, for one run's `by_id` (#30). It only
    skips documents the pattern would not match; the pattern still decides. Built
    on first use, in one pass over the texts, and only for the words that the
    rules look for on behalf of some document in `by_id`."""

    def __init__(
        self, cfg: GroundingConfig, by_id: dict[str, CanonicalDocument]
    ) -> None:
        self._cfg = cfg
        self._by_id = by_id
        self._systems: dict[str, list[CanonicalDocument]] = {}
        self._known: set[str] = set()
        self._holding: dict[tuple[str, str], dict[str, CanonicalDocument]] = {}
        self._built = False

    def _build(self) -> None:
        self._built = True
        for rule in self._cfg.rules:
            self._systems[rule.from_.system] = []
            for owner in self._by_id.values():
                if _applies(rule, owner):
                    for template in rule.match:
                        for phrase in fills(template, owner):
                            self._known |= phrase_words(phrase) or frozenset()
        for doc in self._by_id.values():
            system = doc.anchor.system
            if system not in self._systems:
                continue
            self._systems[system].append(doc)
            for word in words(nfc(f"{doc.title}\n{doc.text}")) & self._known:
                self._holding.setdefault((system, word), {})[doc.doc_id] = doc

    def documents(self, system: str, phrases: list[str]) -> list[CanonicalDocument]:
        """Every document of `system` that any of `phrases` could match."""
        if not self._built:
            self._build()
        found: dict[str, CanonicalDocument] = {}
        for phrase in phrases:
            wanted = phrase_words(phrase)
            if wanted is None or not wanted <= self._known:
                return self._systems.get(system, [])
            holding = sorted(
                (self._holding.get((system, w), {}) for w in wanted), key=len
            )
            found.update(
                (doc_id, doc)
                for doc_id, doc in holding[0].items()
                if all(doc_id in other for other in holding[1:])
            )
        return list(found.values())


def rule_matches(
    owner: CanonicalDocument,
    cfg: GroundingConfig,
    by_id: dict[str, CanonicalDocument],
    first_seen: dict[str, datetime],
    *,
    exclude: frozenset[str] = frozenset(),
    index: MatchIndex | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Rule-selected grounding for `owner`: `(doc_id, reason)` in rank order,
    plus cap and unparseable-date notes. Pure and deterministic over `by_id`.

    Rank is newest first by the rule's `by` facet, else first-seen; undated
    candidates last; `doc_id` breaks every tie, so the order is total.

    `exclude` is a set of `resource_key` values -- typically the owner's own
    key plus every explicitly-grounded document's -- skipped before ranking
    and before the `newest` cap. Deduping AFTER the cap (as `resolve_all` used
    to) lets an explicit doc that also ranks in a rule's top N take one of its
    `newest` slots and then get dropped as a duplicate: the rule cites one
    fewer document than `newest` promises, and the cap note can name a doc
    that was never really capped out.

    `index` saves searching documents that cannot match; the result is the same."""
    path = concept_path(owner.doc_id)
    matched: list[tuple[str, str]] = []
    # Grows as each rule keeps documents, so a later rule ranks and caps only
    # what earlier rules (and the caller's `exclude`) haven't already cited.
    taken = set(exclude)
    notes: list[str] = []
    for i, rule in enumerate(cfg.rules, 1):
        if not _applies(rule, owner):
            continue
        phrases = [(t, p) for t in rule.match for p in fills(t, owner)]
        patterns = [(t, p, phrase_pattern(p)) for t, p in phrases]
        if not patterns:
            continue
        ranked: list[tuple[datetime | None, str, str]] = []
        # Raw unparseable `by` values, keyed by doc_id. A note is worth writing
        # only for a candidate the cap keeps -- one per matched candidate,
        # dropped ones included, is exactly what made the review body grow
        # without bound (measured: 1,500 matches -> 104,048 chars, over
        # GitHub's 65,536-char review-body limit, and nothing commits on
        # failure, so every later run failed the same way).
        unparseable: dict[str, object] = {}
        searched = (
            by_id.values()
            if index is None
            else index.documents(rule.from_.system, [p for _, p in phrases])
        )
        for doc in searched:
            if (
                doc.deleted
                or doc.doc_id == owner.doc_id
                or doc.anchor.system != rule.from_.system
                or resource_key(doc.anchor) in taken
            ):
                continue
            haystack = nfc(f"{doc.title}\n{doc.text}")
            hit = next(((t, p) for t, p, rx in patterns if rx.search(haystack)), None)
            if hit is None:
                continue
            when = None
            if rule.by is not None:
                raw = doc.structured.get(rule.by)
                when = _as_time(raw)
                if raw is not None and when is None:
                    unparseable[doc.doc_id] = raw
            if when is None:
                when = first_seen.get(doc.doc_id)
            reason = (
                f"{path}: grounded by rule {i} ({hit[0]!r} = {hit[1]!r}) "
                f"via {doc.doc_id}"
            )
            ranked.append((when, doc.doc_id, reason))
        ranked.sort(
            key=lambda r: (r[0] is None, -r[0].timestamp() if r[0] else 0.0, r[1])
        )
        kept, dropped = ranked[: rule.newest], ranked[rule.newest :]
        if dropped:
            dropped_ids = [doc_id for _, doc_id, _ in dropped]
            if len(dropped_ids) <= 5:
                tail = ", ".join(dropped_ids)
            else:
                first_five = ", ".join(dropped_ids[:5])
                tail = f"{len(dropped_ids)} (first 5: {first_five}, …)"
            notes.append(f"{path}: rule {i} capped at {rule.newest}; dropped {tail}")
        # In doc_id order, not rank order: rank order is an artifact of `when`,
        # which is not what a reviewer is scanning notes by.
        for doc_id in sorted(doc_id for _, doc_id, _ in kept):
            raw = unparseable.get(doc_id)
            if raw is not None:
                notes.append(
                    f"{path}: rule {i}: {doc_id} has an unparseable "
                    f"{rule.by!r} value {raw!r}; ranked by first-seen"
                )
        for _, doc_id, reason in kept:
            taken.add(resource_key(by_id[doc_id].anchor))
            matched.append((doc_id, reason))
    return matched, notes


def resolve_all(
    owner: CanonicalDocument,
    cfg: GroundingConfig,
    by_id: dict[str, CanonicalDocument],
    first_seen: dict[str, datetime],
    index: MatchIndex | None = None,
) -> tuple[list[CanonicalDocument], list[str]]:
    """Everything that grounds `owner`: explicit grounding first, resolved and
    capped exactly as before, then rule matches on top. A hand-picked source is
    never crowded out by news, and one artifact is cited once."""
    kept, notes = resolve(
        owner, declared_ids(owner, cfg), by_id, max_docs=cfg.max_grounding_docs
    )
    if not cfg.rules:
        return kept, notes
    # Excludes the owner and every explicitly-kept doc BEFORE a rule ranks and
    # caps its candidates -- not after -- so an explicit doc that would also
    # rank in a rule's top `newest` never consumes one of its slots (§4).
    seen = {resource_key(owner.anchor)} | {resource_key(d.anchor) for d in kept}
    matched, rule_notes = rule_matches(
        owner, cfg, by_id, first_seen, exclude=frozenset(seen), index=index
    )
    # Still needed: `rule_matches` dedups its own `matched` list by doc_id, not
    # by resource_key, so two distinct doc_ids that happen to share one
    # resource (e.g. the same artifact mirrored under two systems) can both
    # come back matched here and must still collapse to one citation.
    # One note per rule and phrase, not per document: a page grounded in a dozen
    # reports would otherwise fill the review request with near-identical lines.
    reasons: dict[str, list[str]] = {}
    for doc_id, reason in matched:
        doc = by_id.get(doc_id)
        if doc is None or doc.deleted:
            continue
        key = resource_key(doc.anchor)
        if key in seen:
            continue
        seen.add(key)
        kept.append(doc)
        reasons.setdefault(reason.removesuffix(f" via {doc_id}"), []).append(doc_id)
    grouped = [f"{why} via {', '.join(ids)}" for why, ids in reasons.items()]
    return kept, notes + grouped + rule_notes


def problems_for(cfg: GroundingConfig) -> list[str]:
    """Shape only ([] = ok). Whether an id *resolves* is not a shape question and
    is not fatal -- §2.2, symmetric with the unresolvable-value rule in §3."""
    problems: list[str] = []
    if cfg.max_grounding_docs < 1:
        problems.append("grounding 'max_grounding_docs' must be at least 1")
    for key, values in sorted(cfg.grounding.items()):
        if not is_qualified(key):
            problems.append(
                f"grounding key {key!r} must be a qualified doc_id "
                "('system:native_id'); bare ids are not accepted"
            )
        for value in values:
            if not is_qualified(value):
                problems.append(
                    f"grounding value {value!r} under {key!r} must be a qualified "
                    "doc_id ('system:native_id'); bare ids are not accepted"
                )
    for i, rule in enumerate(cfg.rules, 1):
        where = f"grounding rule {i}"
        if not (rule.for_.type or rule.for_.system or rule.for_.doc):
            problems.append(
                f"{where}: 'for' needs at least one of 'type', 'system', 'doc'"
            )
        for doc_id in rule.for_.doc or []:
            if not is_qualified(doc_id):
                problems.append(
                    f"{where}: 'for.doc' entry {doc_id!r} must be a qualified "
                    "doc_id ('system:native_id')"
                )
        if not rule.match:
            problems.append(f"{where}: 'match' needs at least one phrase")
        for phrase in rule.match:
            if not phrase.strip():
                problems.append(f"{where}: a 'match' phrase is blank")
            elif template_fields(phrase) is None:
                problems.append(
                    f"{where}: 'match' phrase {phrase!r} has unpaired braces; "
                    "fields are {name}"
                )
        if rule.newest < 1:
            problems.append(f"{where}: 'newest' must be at least 1")
    return problems


def declared_ids(doc: CanonicalDocument, cfg: GroundingConfig) -> list[str]:
    """Both declaration sites, unioned and sorted. Sorted because everything
    downstream -- the cap, the sidecar, the diff -- must be deterministic."""
    return sorted(set(doc.grounded_by) | set(cfg.grounding.get(doc.doc_id, [])))


def resolve(
    owner: CanonicalDocument,
    ids: list[str],
    by_id: dict[str, CanonicalDocument],
    *,
    max_docs: int,
) -> tuple[list[CanonicalDocument], list[str]]:
    """Declared ids -> the documents that will actually be cited, plus notes.

    Nothing here raises: an unresolvable or tombstoned target is a fact about
    another system's sync state, not an error in this run (§3)."""
    notes: list[str] = []
    seen = {resource_key(owner.anchor)}
    kept: list[CanonicalDocument] = []

    for gid in sorted(set(ids)):
        if gid == owner.doc_id:
            continue  # self-reference: silent, not a note
        doc = by_id.get(gid)
        if doc is None:
            notes.append(
                f"{concept_path(owner.doc_id)}: grounding {gid} was not found in "
                "the mirror or this fetch and was dropped"
            )
            continue
        if doc.deleted:
            notes.append(
                f"{concept_path(owner.doc_id)}: grounding {gid} is tombstoned "
                "upstream and was dropped"
            )
            continue
        key = resource_key(doc.anchor)
        if key in seen:
            continue  # same artifact, cited once
        seen.add(key)
        kept.append(doc)

    if len(kept) > max_docs:
        dropped = ", ".join(d.doc_id for d in kept[max_docs:])
        notes.append(
            f"{concept_path(owner.doc_id)}: grounding capped at {max_docs}; "
            f"dropped {dropped}"
        )
        kept = kept[:max_docs]
    return kept, notes


SIDECAR_DIR = "_grounding"
"""A subdirectory, deliberately: `load_all` globs `mirror/*.json`, so a sidecar
at the root would be parsed as a CanonicalDocument on every run."""


def _sidecar(mirror: Path, doc_id: str) -> Path:
    return mirror / SIDECAR_DIR / f"{slot_key(doc_id)}.json"


def read_sidecar(mirror: Path, doc_id: str) -> dict[str, str] | None:
    """The grounding hashes recorded when this concept was last published, or
    None if it has never been grounded.

    An unreadable sidecar reads as never-grounded rather than raising. This is
    recoverable state, not a corrupt mirror: it records what a past run did, and
    the repair -- republish the concept and rewrite it -- is exactly what the
    never-grounded answer produces. Raising instead wedges every later run on the
    shared mirror, permanently, because nothing on the failing path ever reaches
    `delete_sidecar`."""
    path = _sidecar(mirror, doc_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text("utf-8"))
        return {str(k): str(v) for k, v in payload["grounding"].items()}
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        KeyError,
        AttributeError,
    ):
        return None


def write_atomic(path: Path, payload: dict) -> None:
    """A sidecar's JSON, written whole or not at all."""
    write_text_atomic(path, json.dumps(payload, sort_keys=True))


def write_sidecar(mirror: Path, doc_id: str, recorded: dict[str, str]) -> None:
    """Written atomically (`write_atomic`); `read_sidecar` tolerates a torn file
    anyway, and this keeps them from being made."""
    payload = {"doc_id": doc_id, "grounding": dict(sorted(recorded.items()))}
    write_atomic(_sidecar(mirror, doc_id), payload)


def delete_sidecar(mirror: Path, doc_id: str) -> None:
    """Idempotent. Called when a grounding set empties and when an owner is
    tombstoned -- NOT writing a file does not remove the one already there, and
    a stale sidecar re-synthesizes its document on every run forever (§4)."""
    _sidecar(mirror, doc_id).unlink(missing_ok=True)


def has_sidecars(mirror: Path) -> bool:
    """Cheap gate for the drift scan: a directory listing, not a mirror load."""
    directory = mirror / SIDECAR_DIR
    return directory.is_dir() and any(directory.glob("*.json"))


def drifted(
    mirror: Path,
    candidates: list[CanonicalDocument],
    resolved: dict[str, list[str]],
    hashes: dict[str, str],
) -> list[str]:
    """Owning doc_ids whose grounding moved since they were last published.

    `resolved` must be POST-resolution, matching what `write_sidecar` recorded.
    Comparing declared ids instead leaves an unresolvable id permanently present
    on one side and absent on the other, re-synthesizing forever (§4)."""
    out: list[str] = []
    for doc in candidates:
        # A missing sidecar is an EMPTY recorded set, not "exempt from drift".
        # Declared grounding that was unresolvable at first publish resolves to
        # nothing, so the pipeline deletes rather than writes the sidecar --
        # and on any fresh multi-system deployment the first system to run has
        # none of the others in the mirror. Skipping here would strand every
        # concept it published, ungrounded forever, once the others synced.
        # This cannot loop: a document declaring nothing has
        # `current == set() == recorded`, and `any(...)` over `{}` is False.
        recorded = read_sidecar(mirror, doc.doc_id) or {}
        current = set(resolved.get(doc.doc_id, []))
        if current != set(recorded):  # rule 3, and rule 2 by construction
            out.append(doc.doc_id)
            continue
        if any(hashes.get(gid) != h for gid, h in recorded.items()):  # rule 1
            out.append(doc.doc_id)
    return sorted(out)


FIRST_SEEN_DIR = "_first_seen"
"""When a document first entered the mirror: the recency fallback for rules
whose date facet is absent (design note 2026-09-18 §5). A subdirectory for the
same reason as SIDECAR_DIR."""


def _first_seen_path(mirror: Path, doc_id: str) -> Path:
    return mirror / FIRST_SEEN_DIR / f"{slot_key(doc_id)}.json"


def _read_first_seen(path: Path) -> tuple[str, datetime] | None:
    """Tolerant like `read_sidecar`: an unreadable record reads as absent and is
    rewritten on the document's next commit, rather than wedging every run."""
    try:
        payload = json.loads(path.read_text("utf-8"))
        moment = datetime.fromisoformat(payload["first_seen"])
        return str(payload["doc_id"]), (
            moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        )
    except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError):
        return None


def first_seen_time(doc: CanonicalDocument) -> datetime:
    """The aware moment `doc` was first seen, from its anchor's `retrieved_at`.
    Naive is taken as UTC, the same convention `_as_time` documents. Pure --
    shared by `record_first_seen` (what gets written) and `with_first_seen`
    (what stands in before it has been), so the naive->UTC rule lives once."""
    when = doc.anchor.retrieved_at
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def with_first_seen(
    first_seen: dict[str, datetime], docs: list[CanonicalDocument]
) -> dict[str, datetime]:
    """`first_seen` overlaid with this run's own non-deleted documents, existing
    records winning (`setdefault`).

    A document a rule matches against can be committed in the SAME run as its
    owner -- one connector emitting both, or a same-system rule (§6) -- and its
    sidecar has not been written yet, so `load_first_seen` alone has never
    heard of it and it ranks as undated (last) instead of by its real recency.
    The next identical-fetch run then finds it dated after all, the rule's
    `newest` selection changes, and an unchanged world stops being a no-op
    (§4). Overlaying this run's own documents closes that: existing records
    always win, so a document already on disk keeps the time it was actually
    first seen, not this run's retrieval time."""
    out = dict(first_seen)
    for doc in docs:
        if not doc.deleted:
            out.setdefault(doc.doc_id, first_seen_time(doc))
    return out


def record_first_seen(mirror: Path, docs: list[CanonicalDocument]) -> None:
    """Write-once, for documents a publishing run commits. Each run records only
    its own documents, so no run writes another connector's state."""
    for doc in docs:
        if doc.deleted:
            continue
        path = _first_seen_path(mirror, doc.doc_id)
        if _read_first_seen(path) is not None:
            continue
        when = first_seen_time(doc)
        write_atomic(path, {"doc_id": doc.doc_id, "first_seen": when.isoformat()})


def load_first_seen(mirror: Path) -> dict[str, datetime]:
    directory = mirror / FIRST_SEEN_DIR
    if not directory.is_dir():
        return {}
    records = (_read_first_seen(p) for p in sorted(directory.glob("*.json")))
    return dict(r for r in records if r is not None)


def delete_first_seen(mirror: Path, doc_id: str) -> None:
    """Idempotent; called when a document is tombstoned."""
    _first_seen_path(mirror, doc_id).unlink(missing_ok=True)
