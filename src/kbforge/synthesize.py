"""Stub synthesizer: a deterministic CanonicalDocument → ProposedChange map.

No LLM. Real synthesis (grounding contract, token budget) is a later increment;
this stub proves the pipeline wiring and gives the validators real structure to
check. kbforge checks synthesis output either way (spec §5)."""

from __future__ import annotations

from typing import Protocol

import yaml

from kbforge import __version__
from kbforge.models import (
    CanonicalDocument,
    ChangeSet,
    ChangeSummary,
    ConceptFrontmatter,
    ProposedChange,
    ResourceAnchor,
    resource_key,
)

_SCALAR = (str, int, float, bool)

# Frontmatter keys the emitter owns on a rendered concept. A facet must never
# occupy one: the laws check the projection, the bundle receives the file, and a
# shadowed key makes those two disagree. `validate` checks all seven on the
# rendered file and binds the five with a projection counterpart (type, links,
# tags, generated.at, sources) back to it; `title`/`description` live only in
# the file, so they are checked for shape alone. `tags` joins because more than
# one writer (the source and a synthesizer) now produces it, so a facet copy
# would shadow the bound value; it is both checked for shape on the file
# (`_check_tags_shape`) and bound to the projection (`_check_carriers_agree`).
OKF_OWNED = frozenset(
    {"type", "title", "description", "generated", "sources", "links", "tags"}
)

# OKF keys kbforge does not emit (design/2026-08-08-okf-02-deferred-
# decisions.md). Without a writer of its own, a facet would be the only one, and
# consumers act on every one of these: `verified` sets the §5.3 trust tier,
# `stale_after` decides freshness, `status` outside draft|stable|deprecated
# means "not current" under v0.3 §5.4, so a product's `status: active` hid the
# concept from current-knowledge filters, `superseded_by` redirects readers to
# another concept, `resource` and `computation` are path fields readers follow
# (§6.2), the other §10 keys make a concept read as an Attested Computation, and
# `resource` names the asset the concept describes. A
# source's status is a fact about the thing, not about the knowledge -- even a
# matching `deprecated` would make the wrong claim. Dropped like an owned key,
# and `validate` refuses them on the rendered file. A source keeps the value
# under another name (kbforge-sql: alias the column) and in `structured`, where
# chunking `group_by` and grounding rules read it.
OKF_RESERVED = frozenset(
    {
        "verified",
        "stale_after",
        "usage_window",
        "status",
        "superseded_by",
        "resource",
        # §10, Attested Computation
        "runtime",
        "parameters",
        "computation",
        "executor",
        "attester",
    }
)

# OKF §7 actor for the stub synthesizer. The LLM synthesizer overrides it with
# the model, matching the spec's own `reference_agent/gemini-2.5-pro` example
# where the version slot carries the model rather than the tool's release.
_DEFAULT_ACTOR = f"kbforge/{__version__}"


def concept_path(doc_id: str) -> str:
    """Deterministic bundle path from a doc_id ("system:native_id"). The system
    is a path segment, so two systems never share a path; the fetch contract
    rejects one that could not be a folder."""
    system, _, native = doc_id.partition(":")
    stem = native.removesuffix(".md").strip("/")
    return f"concepts/{system}/{stem}/overview.md"


def sync_branch(system: str) -> str:
    """The branch a system's review request lives on, unless configured."""
    return f"sync/{system}"


def _facets(structured: dict) -> dict:
    """Filterable frontmatter keys from a doc's `structured` fields (law 1).

    Keys kbforge owns are dropped rather than carried. Facets are merged into
    top-level frontmatter at render time, so a source field named `type` or
    `links` would otherwise overwrite the OKF field in the shipped file while
    the projection kept the good value — and every law checks the projection.
    `local_files` reserves these keys on its own side; dropping them here makes
    the emitter safe for any connector, including a third-party one that passes
    an upstream record straight through."""

    def ok(v: object) -> bool:
        if isinstance(v, _SCALAR):
            return True
        return isinstance(v, list) and all(isinstance(i, _SCALAR) for i in v)

    return {
        k: v
        for k, v in structured.items()
        if k not in OKF_OWNED | OKF_RESERVED and v not in (None, "", [], {}) and ok(v)
    }


def _source_tags(structured: dict) -> list[str]:
    """A source's own `tags`, normalized: a string is one tag, an int or float
    is coerced with `str()` (a SQL source's numeric column is exactly this --
    a year, a version number), and everything else -- including `bool`, which
    `isinstance(v, int)` would otherwise catch since `bool` subclasses `int` --
    is dropped. Normalized rather than rejected -- a source's tags are its
    data, and one odd value must not fail the whole concept."""
    raw = structured.get("tags")
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out: set[str] = set()
    for v in values:
        if isinstance(v, bool):
            continue
        if isinstance(v, str):
            v = v.strip()
        elif isinstance(v, (int, float)):
            v = str(v)
        else:
            continue
        if v:
            out.add(v)
    return sorted(out)


def _generated(fm: ConceptFrontmatter) -> dict:
    """The OKF `generated` block (§5.2), which supersedes v0.1 `timestamp`.

    `at` is the anchor's `retrieved_at` — a fetch time standing in for "last
    meaningful change". The no-op rule makes that honest for the ordinary case:
    a concept is re-synthesized only when its canonical form changed, so the
    fetch that rewrote it is its last meaningful change.

    There is one real exception. `pipeline.run` pulls *referrers* out of the
    mirror when a link target is tombstoned and re-renders them to drop the
    dangling link; their canonical form did not change, so their anchors still
    carry an earlier run's `retrieved_at` while the file genuinely did change.
    `generated.at` under-reports there. That is the safe direction — a consumer
    reads the concept as staler than it is, never fresher — which is why it
    ships, but the equivalence above is not unconditional and should not be
    quoted as though it were."""
    out: dict = {"by": fm.generated_by}
    if fm.generated_at is not None:
        out["at"] = fm.generated_at.isoformat()
    return out


def label(doc_id: str) -> str:
    """The footnote label for a document: its doc_id, with only what cannot stand
    in a label percent-encoded (whitespace, brackets, `^`, backslash, backtick, and
    `|`, which ends a table cell)."""
    return "".join(
        "".join(f"%{b:02X}" for b in c.encode("utf-8"))
        if c.isspace() or not c.isprintable() or c in "[]^\\`%|"
        else c
        for c in doc_id
    )


def _source_entry(anchor: ResourceAnchor) -> dict:
    """One OKF `sources` entry (§5.1).

    `resource` is REQUIRED within an entry. §5.1 enumerates two kinds of value —
    a concrete artifact a consumer can follow, or a population/scope descriptor
    it cannot ("all queries in BigQuery project X") — and when the anchor has no
    URL, kbforge's fallback is neither: `system:native_id` names one concrete
    artifact that the consumer still cannot follow, a third case the spec does
    not enumerate. It is the honest value available (it is the doc_id, so it is
    stable and joinable) and §11 forbids consumers from rejecting it, but do not
    read it as spec-sanctioned.

    `content_hash` is carried as a producer extension key. §4.1 permits extra
    *frontmatter* keys and §11 forbids rejecting unknown ones; §5.1 enumerates
    entry fields without an explicit extension clause, so reading that
    permission down into an entry is reasonable rather than certain. It is what
    makes a published concept auditable back to the canonical form it was
    synthesized from."""
    return {
        "id": f"{anchor.system}:{anchor.native_id}",
        # `resource_key`, not the same expression written out again: this is the
        # rendering side of the dual carrier and `validate._expected_resources`
        # is the gate side. Two copies of the rule can drift, and the value they
        # disagree about is exactly what binds file to projection.
        "resource": resource_key(anchor),
        "content_hash": anchor.content_hash,
    }


def _render(
    doc: CanonicalDocument,
    fm: ConceptFrontmatter,
    *,
    title: str,
    description: str,
    body: str,
    cites: bool = False,
) -> str:
    front: dict = {
        "type": fm.type,
        "title": title,
        "description": description,
        "generated": _generated(fm),
    }
    # `_facets` has already dropped anything named like a key kbforge owns, so
    # this update cannot shadow the four above (see OKF_OWNED).
    front.update(fm.facets)
    front["sources"] = [_source_entry(a) for a in fm.sources]
    if cites:
        # A footnote's label must BE the `id` (OKF §5.1), so an id a label cannot
        # hold is encoded in both. Never the owner's: it identifies the concept.
        for entry in front["sources"][1:]:
            entry["id"] = label(entry["id"])
    if fm.links:
        front["links"] = fm.links
    if fm.tags:
        front["tags"] = fm.tags
    head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{head}\n---\n\n# {title}\n\n{body}\n"


def assemble(
    items: list[tuple[CanonicalDocument, str, str, str]],
    changeset: ChangeSet,
    existing_paths: frozenset[str] = frozenset(),
    *,
    generated_by: str = _DEFAULT_ACTOR,
    grounding: dict[str, list[CanonicalDocument]] | None = None,
    tags: dict[str, list[str]] | None = None,
    actors: dict[str, str] | None = None,
    cited: dict[str, list[str]] | None = None,
) -> ProposedChange:
    """Build the ProposedChange frame from per-doc prose (doc, title, description,
    body). Every synthesizer produces `items` its own way and shares this assembly, so
    the kbforge-owned structural frame is identical regardless of prose source.

    `cited` marks the documents whose body carries footnotes, and what they cite."""
    known = {concept_path(doc.doc_id) for doc, *_ in items} | set(existing_paths)
    files: dict[str, str] = {}
    concepts: dict[str, ConceptFrontmatter] = {}
    summary = ChangeSummary()
    for doc, title, description, body in items:
        path = concept_path(doc.doc_id)
        links = [concept_path(r) for r in doc.relations]
        fm = ConceptFrontmatter(
            type=str(doc.structured.get("type") or "concept"),
            facets=_facets(doc.structured),
            # Owning anchor first (§6): the validator compares resources as sets,
            # so this ordering is convention, and it is what tells a reader which
            # system owns the concept without a new OKF field.
            sources=[
                doc.anchor,
                *(g.anchor for g in (grounding or {}).get(doc.doc_id, [])),
            ],
            links=sorted(p for p in links if p in known),  # drop dangling (law 2)
            tags=sorted(
                set(_source_tags(doc.structured))
                | set((tags or {}).get(doc.doc_id, []))
            ),
            generated_at=doc.anchor.retrieved_at,
            generated_by=(actors or {}).get(doc.doc_id, generated_by),
        )
        concepts[path] = fm
        files[path] = _render(
            doc,
            fm,
            title=title,
            description=description,
            body=body,
            cites=doc.doc_id in (cited or {}),
        )
        summary.sources_changed.append(doc.anchor)
    summary.claims_added = sorted(concept_path(x) for x in changeset.added)
    summary.claims_modified = sorted(concept_path(x) for x in changeset.modified)
    # Paths, not doc_ids: the review body must speak one identifier format.
    summary.claims_removed = sorted(concept_path(x) for x in changeset.removed)
    # A deletion-only run has no items, so the system has to come from the
    # removed doc_ids. Falling back to a literal would publish to a different
    # branch and open a second review request — and so would deriving the two
    # cases from two different fields, which is why both read the doc_id's
    # "system:native_id" prefix rather than one reading doc_id and the other
    # anchor.system. Nothing enforces that a connector keeps those two in
    # agreement (every shipped one does), and a plugin where they diverged
    # would otherwise get a second branch and a second review request on its
    # deletion-only runs.
    if items:
        system = items[0][0].doc_id.partition(":")[0]
    elif changeset.removed:
        system = changeset.removed[0].partition(":")[0]
    else:
        system = "source"
    return ProposedChange(
        branch_hint=sync_branch(system),
        files=files,
        concepts=concepts,
        summary=summary,
        cited={concept_path(i): ids for i, ids in (cited or {}).items()},
    )


class Synthesizer(Protocol):
    def synthesize(
        self,
        changed_docs: list[CanonicalDocument],
        changeset: ChangeSet,
        existing_paths: frozenset[str] = frozenset(),
    ) -> ProposedChange: ...


class GroundingSynthesizer(Protocol):
    """A synthesizer that reads grounding documents and cites them in `sources`.

    A separate protocol rather than a widening of `Synthesizer`: adding either
    `grounds` or the `grounding=` parameter there makes it a required structural
    member, so every synthesizer written before 0.8.0 stops being assignable --
    the exact population this design keeps working. A protocol cannot express
    "a method that may or may not accept this keyword".

    Nothing declares conformance; an implementation satisfies this structurally
    by having the attribute and the parameter.
    """

    grounds: bool

    def synthesize(
        self,
        changed_docs: list[CanonicalDocument],
        changeset: ChangeSet,
        existing_paths: frozenset[str] = frozenset(),
        grounding: dict[str, list[CanonicalDocument]] | None = None,
    ) -> ProposedChange: ...


class StubSynthesizer:
    """Deterministic, no LLM: title and description mirror the source; body is the
    canonical text verbatim. The default synthesizer and the test baseline."""

    grounds = False
    """The body is the source verbatim, so citing a grounding document would claim
    a provenance the artifact does not have (§7)."""

    def synthesize(
        self,
        changed_docs: list[CanonicalDocument],
        changeset: ChangeSet,
        existing_paths: frozenset[str] = frozenset(),
    ) -> ProposedChange:
        items = [(doc, doc.title, doc.title, doc.text) for doc in changed_docs]
        return assemble(items, changeset, existing_paths)


def synthesize(
    changed_docs: list[CanonicalDocument],
    changeset: ChangeSet,
    existing_paths: frozenset[str] = frozenset(),
) -> ProposedChange:
    """Backwards-compatible module entry point; delegates to StubSynthesizer."""
    return StubSynthesizer().synthesize(changed_docs, changeset, existing_paths)
