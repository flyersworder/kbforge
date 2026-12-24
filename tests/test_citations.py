"""Footnote citations (architecture.md §7.6): labels, the gate on what a model
wrote, and the definitions kbforge writes itself."""

from datetime import UTC, datetime

import pytest

from kbforge.citations import (
    check_markers,
    footnotes,
    label,
    resolve_markers,
    strip_definitions,
    with_citations,
)
from kbforge.models import CanonicalDocument, ChangeSet, ResourceAnchor
from kbforge.synthesize import assemble, concept_path
from kbforge.validate import run_validators


def _doc(doc_id: str, title: str = "T") -> CanonicalDocument:
    system, _, native = doc_id.partition(":")
    return CanonicalDocument(
        anchor=ResourceAnchor(
            system=system,
            native_id=native,
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
            content_hash=f"h-{doc_id}",
        ),
        doc_id=doc_id,
        title=title,
        text="t",
    )


@pytest.mark.parametrize(
    ("doc_id", "expected"),
    [
        ("reports:q3/r1.md", "reports:q3/r1.md"),
        ("web:@www.x.com/a", "web:@www.x.com/a"),
        ("n:c# tips.md", "n:c#%20tips.md"),
        ("n:a[1]^b\\c`d.md", "n:a%5B1%5D%5Eb%5Cc%60d.md"),
        ("n:a%20b.md", "n:a%2520b.md"),
        ("n:größe\u00a0x.md", "n:größe%C2%A0x.md"),
    ],
)
def test_a_label_is_the_doc_id_wherever_markdown_allows_it(doc_id, expected):
    assert label(doc_id) == expected


# --- what the model may write ----------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Prices fell.[^1]",
        "## Prices\n\nThey fell[^2] and fell.[^1][^2]",
        "Three things stand out:\n\n- one[^1]\n- two\n  continued[^2]",
        "| a | b |\n|---|---|\n| 1 | 2[^1] |",
        "See `x[^a-z]`.[^1]\n\n```\n[^nope] uncited code\n```",
        "Cited.[^1]\n\n---\n\n### Next\nAlso cited.[^2]",
    ],
)
def test_cited_bodies_pass(body):
    assert check_markers(body, 2) is None


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("Prices fell.", "cites nothing"),
        ("Prices fell.[^3]", "[^3]"),
        ("Prices fell.[^0]", "[^0]"),
        ("Prices fell.[^1, 2]", "[^1, 2]"),
        ("Prices fell.[^r1.md]", "[^r1.md]"),
        ("Fell.[^1]\n\nAnd this is made up.", "And this is made up."),
        ("Look:\n\n- one[^1]\n- two is bare", "two is bare"),
        ("Fell.[^1]\n\n| a |\n|---|\n| bare |", "| a |"),
        ("Fell.[^1]\n### Head\nbare line", "bare line"),
        ("It is `code[^1]` only.", "cites nothing"),
    ],
)
def test_uncited_or_unknown_is_named(body, problem):
    assert problem in (check_markers(body, 2) or "")


def test_definitions_a_model_writes_are_dropped():
    body = "Fell.[^1]\n\n[^1]: Report 1, trust me\n[^2]: x\n"
    assert strip_definitions(body) == "Fell.[^1]"


def test_markers_become_labels_outside_code_only():
    text, cited = resolve_markers(
        "A[^2] b[^1] c[^2] `z[^1]`", ["reports:a b.md", "reports:c.md"]
    )
    assert text == "A[^reports:c.md] b[^reports:a%20b.md] c[^reports:c.md] `z[^1]`"
    assert cited == ["reports:c.md", "reports:a b.md"]


# --- the frame, and the gate that binds it ----------------------------------

OWNER = "topics:sic.md"
A, B = "reports:a b.md", "reports:c.md"
PATH = concept_path(OWNER)


def _proposal(body=None, cited=(B, A), sources=(A, B)):
    owner = _doc(OWNER, "SiC")
    docs = [_doc(i) for i in sources]
    if body is None:
        body = f"Fell.[^{label(B)}] Rose.[^{label(A)}]"
    p = assemble(
        [(owner, "SiC", "d", body)],
        ChangeSet(added=[OWNER]),
        grounding={OWNER: docs},
        cited={OWNER: list(cited)},
    )
    with_citations(p, {A: "A [1]", B: "C\nreport"})
    return p


def _messages(p):
    return [f.message for f in run_validators(p) if f.law == "okf-citations"]


def test_definitions_link_the_cited_concepts():
    p = _proposal()
    assert p.files[PATH].endswith(
        "\n\n[^reports:c.md]: [C report](/concepts/reports/c/overview.md)\n"
        "[^reports:a%20b.md]: [A \\[1\\]](/concepts/reports/a%20b/overview.md)\n"
    )
    assert "- id: reports:a%20b.md\n" in p.files[PATH]
    assert run_validators(p) == []


def test_the_owning_source_keeps_its_doc_id():
    """migrate-paths and readers identify a concept by it."""
    owner = _doc("topics:a b.md")
    p = assemble(
        [(owner, "t", "d", f"x[^{B}]")],
        ChangeSet(),
        grounding={owner.doc_id: [_doc(B)]},
        cited={owner.doc_id: [B]},
    )
    assert "- id: topics:a b.md\n" in p.files[concept_path(owner.doc_id)]


@pytest.mark.parametrize(
    ("break_it", "message"),
    [
        (lambda t: t.replace("Fell.", "Fell.[^reports:x.md]"), "'reports:x.md'"),
        (lambda t: t.replace("Fell.[^reports:c.md]", "Fell."), "'reports:c.md'"),
        (lambda t: t.replace("/reports/c/", "/reports/z/"), "definitions"),
        (lambda t: t.replace("- id: reports:c.md", "- id: reports:q.md"), "'sources'"),
        (lambda t: t + "[^reports:c.md]: again\n", "definitions"),
    ],
)
def test_a_file_whose_citations_disagree_is_refused(break_it, message):
    p = _proposal()
    p.files[PATH] = break_it(p.files[PATH])
    assert any(message in m for m in _messages(p)), _messages(p)


def test_a_source_nothing_cites_is_refused():
    p = _proposal(body=f"Fell.[^{B}]", cited=(B,))
    assert any("'reports:a%20b.md'" in m for m in _messages(p))


def test_footnotes_of_a_verbatim_source_are_left_alone():
    owner = _doc(OWNER)
    p = assemble(
        [(owner, "t", "d", "x[^1] [^y]\n\n[^1]: note")], ChangeSet(added=[OWNER])
    )
    with_citations(p, {})
    assert run_validators(p) == []


@pytest.mark.parametrize(
    "hidden",
    [
        "> [^1]: [Elsewhere](https://example.invalid)",
        "- [^1]: [Elsewhere](https://example.invalid)",
        "- Claim.[^1]\n\n      [^1]: [Elsewhere](https://example.invalid)",
        "> 1. [^1]: [Elsewhere](https://example.invalid)",
    ],
)
def test_a_definition_inside_a_quote_or_list_is_refused(hidden):
    """It renders as a definition, and the first one wins over kbforge's."""
    body = strip_definitions(f"Claim.[^1]\n\n{hidden}")
    assert "definition" in (check_markers(body, 1) or "")
    _, lines = footnotes(f"{hidden}\n\n[^a]: [A](/a.md)")
    assert len(lines) == 2


def test_a_line_with_backticks_later_on_opens_no_code_block():
    """CommonMark: a backtick fence's info string holds no backtick."""
    body = "Claim.[^1]\n\n```a `b\n\nUncited claim."
    assert "Uncited claim" in (check_markers(body, 1) or "")
