from __future__ import annotations

from datetime import UTC, datetime

import pytest

from okfquery.parse import Problem, is_reserved, parse

GOOD = """---
type: concept
title: Bucket naming
description: How buckets are named.
generated:
  by: kbforge/0.8.0
  at: 2026-08-23T09:00:00+00:00
owner: platform
sources:
  - id: wiki:naming
    resource: https://wiki/naming
    content_hash: abc123
  - id: notes:naming
    resource: notes:naming
    content_hash: def456
links:
  - concepts/other/overview.md
---

# Bucket naming

Body text.
"""


def kinds(content: str) -> list[str]:
    return [p.kind for p in parse(content).problems]


def detail_for(content: str, kind: str) -> str:
    return next(p.detail for p in parse(content).problems if p.kind == kind)


def test_good_concept_has_no_problems():
    assert parse(GOOD).problems == []


def test_good_concept_fields():
    c = parse(GOOD)
    assert c.type == "concept"
    assert c.title == "Bucket naming"
    assert c.description == "How buckets are named."
    assert c.generated_by == "kbforge/0.8.0"
    assert c.generated_at == datetime(2026, 8, 23, 9, 0, tzinfo=UTC)
    assert c.body.startswith("# Bucket naming")


def test_facets_exclude_okf_owned_keys():
    # `owner` is a facet; `type`/`title`/`sources`/`links`/`generated` are not.
    assert parse(GOOD).facets == {"owner": "platform"}


def test_sources_keep_order_so_ordinal_survives():
    pairs = [(i, s["id"]) for i, s in parse(GOOD).sources]
    assert pairs == [(0, "wiki:naming"), (1, "notes:naming")]


def test_a_file_without_frontmatter_is_silently_not_a_concept():
    # §3.2 rule 2: a README.md or AGENTS.md in a bundle is not a concept, and
    # not a problem either.
    c = parse("# Just a heading\n")
    assert (c.is_concept, c.fenced, c.problems) == (False, False, [])


def test_a_fence_must_open_the_file():
    # §4: the file MUST start with a line that is exactly `---`.
    assert parse("\n---\ntype: c\n---\n").is_concept is False
    assert parse("--- \ntype: c\n---\n").is_concept is False
    assert parse("---\ntype: c\n---\n").is_concept is True


@pytest.mark.parametrize("type_", ["", "'  '", "~", "3"])
def test_a_fenced_file_without_a_type_is_not_a_concept_with_a_warning(type_):
    c = parse(f"---\ntitle: t\ntype: {type_}\n---\n\nbody\n")
    assert c.is_concept is False
    assert [(p.kind, p.severity) for p in c.problems] == [("no-type", "warning")]


def test_only_type_is_required():
    # §4.1: "A concept that has only `type` is fully conformant." kbforge's own
    # laws require more of what kbforge emits; a reader must not.
    c = parse("---\ntype: concept\n---\n\nbody\n")
    assert (c.is_concept, c.problems) == (True, [])


def test_unterminated_frontmatter_is_distinct_from_invalid_yaml():
    # These two are the pair most likely to be conflated: both leave the parser
    # with nothing usable, and kbforge's own _parse_frontmatter collapses them.
    unterminated = detail_for("---\ntype: concept\n", "unterminated-frontmatter")
    invalid = detail_for("---\ntype: [unclosed\n---\n\nbody\n", "invalid-yaml")
    assert "closing '---'" in unterminated
    assert "YAML" in invalid
    assert unterminated != invalid


def test_frontmatter_not_mapping():
    assert "list" in detail_for(
        "---\n- a\n- b\n---\n\nbody\n", "frontmatter-not-mapping"
    )


@pytest.mark.parametrize(
    "kind",
    ["unterminated-frontmatter", "invalid-yaml", "frontmatter-not-mapping"],
)
def test_unreadable_frontmatter_is_an_error(kind):
    # §11.1: each frontmatter block parses as a YAML mapping, or the bundle is
    # not conformant.
    assert Problem(kind, "x").severity == "error"


def test_bad_generated_when_not_a_mapping():
    content = (
        "---\ntype: c\ntitle: t\ndescription: d\n"
        "generated: nope\nsources: []\n---\n\nb\n"
    )
    assert "mapping" in detail_for(content, "bad-generated")


def test_generated_without_by_is_ignored_whole():
    # §11.2 rule 3: an entry without its REQUIRED key is ignored, with a warning.
    c = parse("---\ntype: c\ngenerated:\n  at: 2026-08-23T09:00:00Z\n---\n")
    assert c.generated_at is None and c.generated_by is None
    assert [(p.kind, p.severity) for p in c.problems] == [("bad-generated", "warning")]


@pytest.mark.parametrize("at", ["2026-06-30", "'2026-06-30'"])
def test_a_date_only_timestamp_is_the_start_of_that_day_in_utc(at):
    # §5: a YAML-native date or a quoted one; both are valid in v0.3.
    c = parse(f"---\ntype: c\ngenerated: {{by: x/1, at: {at}}}\n---\n")
    assert c.problems == []
    assert c.generated_at == datetime(2026, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize("at", ["2026-06-30T14:00:00Z", "'2026-06-30T14:00:00+02:00'"])
def test_native_and_quoted_date_times_are_both_accepted(at):
    c = parse(f"---\ntype: c\ngenerated: {{by: x/1, at: {at}}}\n---\n")
    assert c.problems == []
    assert c.generated_at is not None and c.generated_at.utcoffset() is not None


def test_bad_timestamp_when_unparseable():
    content = (
        "---\ntype: c\ntitle: t\ndescription: d\n"
        "generated:\n  by: x/1\n  at: not-a-date\nsources: []\n---\n\nb\n"
    )
    assert "not-a-date" in detail_for(content, "bad-timestamp")
    assert parse(content).generated_at is None


def test_naive_timestamp_is_kept_but_flagged():
    content = (
        "---\ntype: c\ntitle: t\ndescription: d\n"
        "generated:\n  by: x/1\n  at: 2026-08-23T09:00:00\nsources: []\n---\n\nb\n"
    )
    c = parse(content)
    assert "naive-timestamp" in [p.kind for p in c.problems]
    # Kept and read as UTC so staleness queries degrade rather than vanish.
    assert c.generated_at == datetime(2026, 8, 23, 9, 0, tzinfo=UTC)


def test_bad_sources_names_the_ordinal():
    content = (
        "---\ntype: c\ntitle: t\ndescription: d\ngenerated:\n  by: x/1\n"
        "  at: 2026-08-23T09:00:00+00:00\nsources:\n  - id: a\n---\n\nb\n"
    )
    detail = detail_for(content, "bad-sources")
    assert "0" in detail and "resource" in detail
    # §11.2 rule 3: the entry is ignored, with a warning.
    assert parse(content).sources == []


def test_an_ignored_source_keeps_its_neighbours_ordinals():
    content = (
        "---\ntype: c\nsources:\n  - id: a\n    resource: https://a\n"
        "  - id: broken\n  - id: c\n    resource: https://c\n---\n"
    )
    assert [(i, s["id"]) for i, s in parse(content).sources] == [(0, "a"), (2, "c")]


def test_one_source_as_a_bare_mapping_is_a_list_of_one():
    # §11.2 rule 2.
    c = parse("---\ntype: c\nsources: {id: a, resource: https://a}\n---\n")
    assert c.problems == []
    assert [(i, s["resource"]) for i, s in c.sources] == [(0, "https://a")]


def test_path_fields_are_collected():
    c = parse(
        "---\ntype: c\nresource: /tables/orders.md\nsuperseded_by: ./new.md\n"
        "sources: [{resource: ../p.md}]\nexecutor: {resource: /references/x.md}\n"
        "---\n\nSee [x](./x.md).\n"
    )
    assert c.path_fields == [
        ("sources", "../p.md"),
        ("resource", "/tables/orders.md"),
        ("superseded_by", "./new.md"),
        ("executor", "/references/x.md"),
    ]
    assert c.body_links == ["./x.md"]


def test_bad_links():
    content = (
        "---\ntype: c\ntitle: t\ndescription: d\ngenerated:\n  by: x/1\n"
        "  at: 2026-08-23T09:00:00+00:00\nsources: []\nlinks:\n  - 3\n---\n\nb\n"
    )
    assert "3" in detail_for(content, "bad-links")
    assert parse(content).links == []


@pytest.mark.parametrize("name", ["index.md", "log.md"])
def test_reserved_names_are_never_concepts(name):
    # §3.1, whatever frontmatter they contain (§11.2: MUST NOT).
    assert is_reserved(name) is True


def test_non_reserved_name_is_not_reserved():
    assert is_reserved("overview.md") is False


def test_problem_is_hashable_so_tests_can_use_sets():
    assert {Problem("a", "b")} == {Problem("a", "b")}
