"""okfquery against a bundle another producer wrote, shaped like OKF v0.3's own
examples: concepts in topic folders, relative and `/`-rooted links, path fields
that point at concepts, footnote citations, a README, an asset, a hidden
directory. Nothing here comes from kbforge, which is the point."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from okfquery import load
from okfquery.cli import main
from okfquery.related import render_related

V03 = Path(__file__).parent / "fixtures" / "v03"
MARGIN = "metrics/gross-margin.md"
LEGACY = "metrics/gross-margin-legacy.md"
ORDERS = "tables/orders.md"
STANDARD = "policies/standard.md"


def _all(sql: str, bundle: Path = V03) -> list[tuple]:
    return load(bundle).execute(sql).fetchall()


def test_concepts_are_found_wherever_the_producer_put_them():
    # §3.2: a `.md` file with frontmatter and a non-empty `type`. Not README.md
    # (no frontmatter), not notes/scratch.md (no type), not index.md or log.md
    # (reserved, §3.1), not .drafts/ (dot-paths are not part of the bundle).
    paths = {p for (p,) in _all("select path from concepts")}
    assert paths == {MARGIN, LEGACY, ORDERS, STANDARD}


def test_a_concept_with_only_type_is_conformant_and_check_passes(capsys):
    assert _all(f"select type from concepts where path = '{STANDARD}'") == [("Policy",)]
    assert main(["check", "--bundle", str(V03)]) == 0
    out, err = capsys.readouterr()
    # The typeless note is a warning (§3.2: validators SHOULD warn), not an error.
    assert err.strip() == (
        "notes/scratch.md: warning: no-type: frontmatter has no non-empty 'type', "
        "so this is not a concept (§3.2); skipped"
    )
    assert "no errors, 1 warning(s)" in out


def test_native_yaml_timestamps_load_as_instants():
    (at,) = _all(f"select generated_at from concepts where path = '{MARGIN}'")[0]
    assert at.isoformat() == "2026-06-30T14:00:00+00:00"


def test_graph_edges_come_from_body_links_and_path_fields():
    """§6.4: a link to a concept, and a path field that resolves to one. Both
    in-bundle forms resolve (§6): `./x`, `../x` from the file's directory, `/x`
    from the root, a fragment dropped."""
    edges = set(
        _all(
            "select path, via, resolved from links "
            "where resolved in (select path from concepts)"
        )
    )
    assert edges == {
        (MARGIN, "body", LEGACY),
        (MARGIN, "body", ORDERS),
        (MARGIN, "sources", STANDARD),
        (LEGACY, "superseded_by", MARGIN),
        (ORDERS, "body", MARGIN),
    }


def test_external_and_broken_links_are_kept_but_are_not_edges():
    rows = set(_all("select path, target, resolved from links where via = 'body'"))
    # §6.1: a broken link is not malformed; it may be knowledge not yet written.
    assert (ORDERS, "customers.md", "tables/customers.md") in rows
    # §6 rule 1: a URI is external.
    assert (MARGIN, "https://example.com/docs", None) in rows
    # A link inside a fenced code block is code, not a link; a footnote
    # citation is not a link either.
    assert not any("fake" in target or "^" in target for _, target, _ in rows)


def test_a_path_field_to_an_external_url_or_an_asset_is_no_row():
    # Only path fields that resolve to a concept are edges; the `sources`
    # table already holds the URL.
    assert (
        _all(f"select target from links where path = '{ORDERS}' and via <> 'body'")
        == []
    )
    assert ("https://example.com/margin",) in _all(
        f"select resource from sources where path = '{MARGIN}'"
    )


def test_related_follows_both_link_forms_and_path_fields():
    text = render_related(V03, MARGIN)
    links_to, linked_from, _ = text.split("\n\n# ")
    assert "(metrics/gross-margin-legacy.md)" in links_to
    assert "(tables/orders.md)" in links_to
    assert "(policies/standard.md)" in links_to
    assert "(metrics/gross-margin-legacy.md)" in linked_from  # via superseded_by
    assert "(tables/orders.md)" in linked_from


def test_a_scalar_tags_value_is_one_tag_never_split_at_commas(tmp_path):
    # §11.2 rule 2: a scalar `tags` is one tag. Splitting "a, b" would make it
    # share `a` with the second concept.
    (tmp_path / "x.md").write_text('---\ntype: c\ntags: "a, b"\n---\n')
    (tmp_path / "y.md").write_text("---\ntype: c\ntags: [a]\n---\n")
    (tmp_path / "z.md").write_text('---\ntype: c\ntags: "a, b"\n---\n')
    text = render_related(tmp_path, "x.md")
    assert "(z.md) (shares tags: a, b)" in text, text
    assert "(y.md)" not in text, text


def _bundle(tmp_path: Path, okf_version: str | None) -> Path:
    if okf_version is not None:
        (tmp_path / "index.md").write_text(f'---\nokf_version: "{okf_version}"\n---\n')
    (tmp_path / "metrics").mkdir()
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "p.md").write_text("---\ntype: Policy\n---\n")
    # A v0.2-era bare path field, written from the bundle root.
    (tmp_path / "metrics" / "m.md").write_text(
        "---\ntype: Metric\nsources: [{resource: policies/p.md}]\n---\n"
    )
    return tmp_path


@pytest.mark.parametrize(
    ("version", "edge"), [(None, True), ("0.2", True), ("0.3", False)]
)
def test_bare_path_fields_fall_back_to_the_root_only_for_v02_bundles(
    tmp_path, version, edge
):
    """§6.2 / §12.1: v0.3 resolves a bare path field from its file's directory.
    A bundle declaring 0.2 or earlier, or no version, MAY fall back to the root;
    a v0.3 bundle meant what it wrote."""
    rows = _all(
        "select resolved from links where via = 'sources'", _bundle(tmp_path, version)
    )
    assert rows == ([("policies/p.md",)] if edge else [])


def test_nothing_outside_the_bundle_root_is_read(tmp_path):
    # §3.2 rule 5: symbolic links that leave the root are not followed.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "o.md").write_text("---\ntype: Leak\n---\n")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "in.md").write_text("---\ntype: Concept\n---\n")
    os.symlink(outside / "o.md", bundle / "file-link.md")
    os.symlink(outside, bundle / "dir-link")
    assert _all("select path from concepts", bundle) == [("in.md",)]


# --- whole-branch review findings -------------------------------------------


def test_the_links_key_is_a_raw_path_not_a_uri_reference(tmp_path):
    """kbforge writes `links` entries unencoded (its `## Related` section is
    what percent-encodes them), so a `#` or `%` in a concept path is part of
    the path, not a fragment or an escape."""
    for slug in ("C# tips", "100%25 done"):
        d = tmp_path / "concepts" / slug
        d.mkdir(parents=True)
        (d / "overview.md").write_text("---\ntype: c\n---\n")
    (tmp_path / "a.md").write_text(
        "---\ntype: c\nlinks:\n  - 'concepts/C# tips/overview.md'\n"
        "  - 'concepts/100%25 done/overview.md'\n---\n"
    )
    rows = _all("select resolved from links where via = 'links' order by 1", tmp_path)
    assert rows == [
        ("concepts/100%25 done/overview.md",),
        ("concepts/C# tips/overview.md",),
    ]


def test_a_dangling_symlink_is_skipped_not_a_crash(tmp_path):
    (tmp_path / "in.md").write_text("---\ntype: c\n---\n")
    os.symlink(tmp_path / "missing.md", tmp_path / "dangling.md")
    assert _all("select path from concepts", tmp_path) == [("in.md",)]


def test_check_on_a_directory_with_no_concepts_is_not_an_all_clear_even_with_warnings(
    tmp_path, capsys
):
    (tmp_path / "page.md").write_text("---\ntitle: x\n---\n")
    assert main(["check", "--bundle", str(tmp_path)]) == 2
    assert "no concepts found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "at",
    ["'20260630T140000Z'", "'2026-W26-1T00:00:00Z'", "'2026-06-30T14:00Z'", "20260630"],
)
def test_a_timestamp_outside_rfc_3339_is_a_warning_and_no_value(tmp_path, at):
    # §5: "No other form is valid", however much fromisoformat would accept.
    (tmp_path / "a.md").write_text(
        f"---\ntype: c\ngenerated: {{by: x/1, at: {at}}}\n---\n"
    )
    con = load(tmp_path)
    assert con.execute("select generated_at from concepts").fetchone() == (None,)
    assert con.execute("select kind from problems").fetchall() == [("bad-timestamp",)]
