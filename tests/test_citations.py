"""Footnote citations (architecture.md §7.6): labels, the gate on what a model
wrote, and the definitions kbforge writes itself."""

import random
import re
from datetime import UTC, datetime

import pytest

pytest.importorskip("mdit_py_plugins")

from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin

from kbforge.citations import (
    check_markers,
    definition,
    definition_target,
    footnotes,
    label,
    plain_notes,
    resolve_markers,
    strip_definitions,
    systems,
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
        ("Fell.[^1]\n\n| a |\n|---|\n| bare |", "a | bare"),
        ("Fell.[^1]\n### Head\nbare line", "bare line"),
        ("It is `code[^1]` only.", "inside code"),
    ],
)
def test_uncited_or_unknown_is_named(body, problem):
    assert problem in (check_markers(body, 2) or "")


def test_definitions_a_model_writes_are_dropped():
    body = "Fell.[^1]\n\n[^1]: Report 1, trust me\n[^2]: x\n"
    assert strip_definitions(body) == "Fell.[^1]"


def test_markers_become_labels():
    text, cited = resolve_markers(
        "A[^2] b[^1] c[^2] `[^a-z]`", ["reports:a b.md", "reports:c.md"]
    )
    assert text == "A[^reports:c.md] b[^reports:a%20b.md] c[^reports:c.md] `[^a-z]`"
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
    _, lines = footnotes(f"{hidden}\n\n[^a]: [A](/a.md)", {"r"})
    assert len(lines) == 2


def test_a_line_with_backticks_later_on_opens_no_code_block():
    """CommonMark: a backtick fence's info string holds no backtick."""
    body = "Claim.[^1]\n\n```a `b\n\nUncited claim."
    assert "Uncited claim" in (check_markers(body, 1) or "")


FORGED = "[^1]: [Elsewhere](https://example.invalid)"


@pytest.mark.parametrize(
    "body",
    [
        f"Claim.[^1]\r{FORGED}\rMore.[^1]",
        f"- item[^1]\n\n  ```\n  code\n\nClaim.[^1]\n\n{FORGED}\n\nMore.[^1]",
        f"Claim `a[^1]\n\n{FORGED}\n\nb` more.[^1]",
        f"Claim.[^1]\n\n```\n{FORGED}\n```\n\nMore.[^1]",
    ],
)
def test_no_line_shaped_like_a_definition_passes(body):
    """Even in code: where a code block ends is the renderer's call, not ours."""
    cleaned = strip_definitions(body)
    assert "definition" in (check_markers(cleaned, 1) or "")
    assert footnotes(body, {"r"})[1]


def test_definitions_at_the_end_are_dropped_and_a_claim_is_not():
    assert strip_definitions(f"Claim.[^1]\n\n{FORGED}\n") == "Claim.[^1]"
    body = strip_definitions("[^1]: SiC fell 3%.\n\nMore.[^1]")
    assert "SiC fell 3%." in body and check_markers(body, 1)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("Fell.[^1]\n\nIt collapses, says everyone:", "says everyone"),
        ("Collapses, says everyone:\n\nFell.[^1]", "says everyone"),
        ("Fell.[^1]\n\n<!-- x --> It collapses.", "HTML"),
        ("It collapses. <!-- [^1] -->", "HTML"),
        ("Fell.[^1]\n\n<!--", "HTML"),
        ("Fell.[^1]\n\n<pre>", "HTML"),
        ("- `a rose[^2]\n- `b rose[^1]\n\n`x[^2]`", "inside code"),
        ("Fell.[^1]\n\n`It collapses.`", "It collapses."),
        ("Fell.[^1]\n\n- ```\n  a\n  ```\n  It collapses.", "It collapses."),
        ("Fell.[^1]\n\n```\ncode", "never closed"),
        ("Fell \\[^1].", "inside code"),
        ("Fell.[^1]\n\n<div>\nRose.[^2]", "HTML"),
        ("Fell.[^1] See `a\nRose.[^2] b`", "inside code"),
        ("Intro:\n\n   ~~~\n\nFell.[^1]", "never closed"),
        ("Fell.[^1]\n> It collapses.", "It collapses."),
        ("> Fell.[^1]\n>\n> It collapses.", "It collapses."),
    ],
)
def test_a_claim_cannot_hide_from_the_check(body, problem):
    assert problem in (check_markers(body, 2) or "")


@pytest.mark.parametrize(
    "body",
    [
        "主要结论：\n\n- 价格下降[^1]",
        "In numbers:\n\n| a |\n|---|\n| 1[^1] |",
        "- By region:\n  - EU[^1]\n  - US[^2]",
        "Run this:\n\n```\nkbforge run\n```\n\nDone.[^1]",
        "A line<br>break, <https://x.invalid> and <5%.[^1]",
        "> Quoted:\n>\n> - a[^1]\n> - b[^2]",
        "1. One[^1]\n\n   ```\n   code\n   ```\n\n2. Two[^2]",
    ],
)
def test_a_line_that_introduces_something_needs_no_citation(body):
    assert check_markers(body, 2) is None


def test_what_kbforge_writes_itself_is_not_read_as_a_citation():
    body = "\n# SiC [^1] `prices\n\nFell.[^r:a]\n\n`[^:/]+` \\[^2\\]\n"
    refs, lines = footnotes(body, {"r"})
    assert (refs, lines) == ({"r:a"}, [])


def test_a_source_s_own_footnotes_reach_the_writer_as_words():
    text = "Rose 5%.[^2] See [^note-a].\n\n`[^a-z]+` and `x[^3]`\n\n[^note-a]: Why."
    assert plain_notes(text) == (
        "Rose 5%.(note 2) See (note note-a).\n\n`[^a-z]+` and `x(note 3)`\n\n"
        "(note note-a): Why."
    )


def test_a_pipe_in_an_id_does_not_split_a_table_cell():
    assert label("n:a|b.md") == "n:a%7Cb.md"


ATOMS = [
    *("Fell.[^1]", "Rose.[^2]", "BARE", "BARE:", "[^1]", "[^2]: evil", "[^1]: evil"),
    *("`", "``", "```", "~~~", "`a`", "\\", "<!--", "-->", "<div>", "<b>", "&#96;"),
    *("|", "| a |", "|---|", "# H", "---", "===", ">", "> ", "- ", "1. ", "  "),
    *("    ", "\t", "\r", "\u2028", "**", "[", "](/y)"),
]


def test_a_renderer_agrees_with_every_body_that_passes():
    """The check and the reader's renderer must see the same page. Random bodies
    found more disagreements here than reading the code did."""
    rng = random.Random(44)
    md = MarkdownIt("commonmark").enable("table").use(footnote_plugin)
    passed = 0
    for _ in range(12000):
        parts = [
            rng.choice(ATOMS) + rng.choice(["\n", "\n\n", " ", ""])
            for _ in range(rng.randint(2, 10))
        ]
        body = strip_definitions("".join(parts) + "\n\nEnd.[^1]")
        if check_markers(body, 2):
            continue
        passed += 1
        text, cited = resolve_markers(body, ["r:a", "r:b"])
        page = "\n".join(["# T\n", text, "", *(definition(i, i) for i in cited)])
        html, _, notes = md.render(page).partition('<section class="footnotes">')
        assert notes.count('href="/concepts/') == len(cited), body
        assert "evil" not in notes and "[^r:" not in html, body
        for paragraph in re.findall(r"<p>(.*?)</p>\s*(<\w+)?", html, re.DOTALL):
            bare = "BARE" in paragraph[0] and "footnote-ref" not in paragraph[0]
            assert not bare or paragraph[0].rstrip("* ").endswith(":"), body
    assert passed > 200


@pytest.mark.parametrize(
    "body",
    [
        "Names match `[^a-zA-Z0-9:_-]`.[^1] Rose.[^2]",
        "Both:[^1][^2]\n\n```\nre.sub(r'[^\\w:.-]', '', s)\n```",
    ],
)
def test_a_pattern_with_a_colon_is_not_a_citation(body):
    """It passed the check, and then the law stopped the whole source."""
    assert check_markers(body, 2) is None
    text, cited = resolve_markers(body, [A, B])
    assert footnotes(text, systems(cited))[0] == {label(i) for i in cited}


def test_a_label_of_a_cited_system_is_still_a_citation():
    assert footnotes("Fell.[^r:zz]", {"r"})[0] == {"r:zz"}


@pytest.mark.parametrize("url", ["https://e.com/r", "www.e.com", "https://e.com/r."])
def test_a_marker_after_a_bare_url_stays_out_of_its_link(url):
    """GitHub links a bare URL up to the next space, footnote included."""
    text, _ = resolve_markers(f"See {url}[^1][^2]", ["r:a", "r:b"])
    assert text == f"See {url} [^r:a][^r:b]"


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("SiC fell 90%.\n---\n\nFell.[^1]", "SiC fell 90%"),
        ("| Q | P |\n|---|\n| Q1 | -6%[^1] |", "|---|"),
        ("Fell.[^1]\n\n- [ ] [^1]: word", "definitions"),
        ("Fell.[^1] Rose.[^ 2]", "[^ 2]"),
        ("Fell [^1](2025).", "("),
    ],
)
def test_what_would_render_wrong_is_refused(body, named):
    assert named in (check_markers(body, 2) or "")


@pytest.mark.parametrize(
    "body", ["The report says:\n\n> Fell 3%.[^1]", "Fell.[^1]\n\n<br>\n\nRose.[^2]"]
)
def test_a_quote_s_introduction_and_a_lone_break_pass(body):
    assert check_markers(body, 2) is None


@pytest.mark.parametrize("space", ["\u3000", "\u00a0", "\u202f", "\u2028"])
def test_an_id_with_an_unusual_space_can_be_cited(space):
    line = definition(f"r:x{space}y.md", "T")
    assert definition_target(line) == (
        label(f"r:x{space}y.md"),
        concept_path(f"r:x{space}y.md"),
    )


def test_a_note_defined_outside_the_extract_is_still_a_note():
    whole = "Fell.[^a]\n\n[^a]: Survey."
    assert plain_notes("Fell.[^a]", whole) == "Fell.(note a)"
