import pytest

from okfquery.links import body_links, resolve

SRC = "metrics/gross-margin.md"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # §6 rule 3: no leading `/` resolves from the file's own directory.
        ("./gross-margin-legacy.md", "metrics/gross-margin-legacy.md"),
        ("revenue.md", "metrics/revenue.md"),
        ("../tables/orders.md", "tables/orders.md"),
        # §6 rule 2: a leading `/` resolves from the bundle root.
        ("/policies/margin-standard.md", "policies/margin-standard.md"),
        # Fragments and queries are not part of the file.
        ("/tables/orders.md#schema", "tables/orders.md"),
        ("revenue.md?x=1", "metrics/revenue.md"),
        # §6 Identifiers: percent-encoded in the file, decoded as a path.
        ("my%20concept.md", "metrics/my concept.md"),
        # A fragment alone names a place in the file itself.
        ("#definition", SRC),
        # Directories resolve too; they are just not concepts.
        ("/tables/", "tables"),
    ],
)
def test_both_in_bundle_forms_resolve(value, expected):
    assert resolve(SRC, value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/x.md",  # §6 rule 1: a URI scheme is external
        "mailto:someone@example.com",
        "products:TLE9",  # a kbforge source id is a URI by RFC 3986's grammar
        "//cdn.example.com/x.md",  # a network path
        "../../outside.md",  # past the bundle root: external, never read
        "/../outside.md",
        "",
    ],
)
def test_values_outside_the_bundle_resolve_to_none(value):
    assert resolve(SRC, value) is None


def test_a_kbforge_source_id_with_an_underscore_is_a_relative_path():
    # `_` is not legal in a URI scheme, so `local_files:x` is a relative path.
    # It resolves to no concept, so it is never an edge -- but it is not None.
    assert resolve("concepts/x/overview.md", "local_files:x.md") == (
        "concepts/x/local_files:x.md"
    )


def test_body_links_are_inline_and_reference_style_only():
    body = (
        "See [a](./a.md) and [b][ref], `[c](code.md)` and ![img](i.png).\n"
        "An autolink <https://example.com> is not a link.\n\n"
        "[ref]: ../b.md\n\n"
        "```\n[d](fenced.md)\n```\n\n"
        "    [e](indented.md)\n\n"
        "| a | b |\n|---|---|\n| [t](table.md) | x |\n\n"
        "[s](<my concept.md>) and [p](a(b).md)\n"
    )
    assert body_links(body) == [
        "./a.md",
        "../b.md",
        "table.md",
        "my%20concept.md",
        "a(b).md",
    ]


def test_a_footnote_definition_is_not_a_link_definition():
    # `[^src]: https://...` parses as a CommonMark link reference definition,
    # which would make every `[^src]` citation a link. A real link inside the
    # footnote text is still a link.
    body = (
        "A claim.[^src] Another.[^two]\n\n"
        "[^src]: https://example.com/schema\n"
        "[^two]: See [orders](/tables/orders.md)\n"
    )
    assert body_links(body) == ["/tables/orders.md"]


def test_a_wikilink_is_not_a_link():
    assert body_links("See [[orders]].\n") == []
