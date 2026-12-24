"""The bundle layout before the system was in the path (architecture.md §5.4)."""

import pytest

from kbforge.layout import check_layout, legacy_concept_path


@pytest.mark.parametrize(
    "doc_id, path",
    [
        ("products:42", "concepts/42/overview.md"),
        ("local_files:a/b.md", "concepts/a/b/overview.md"),
        ("web:https://x/y", "concepts/https://x/y/overview.md"),
    ],
)
def test_legacy_concept_path_is_the_old_rule(doc_id, path):
    assert legacy_concept_path(doc_id) == path


def _check(doc_id: str, published: set[str], *known: str) -> tuple[list, list]:
    result = check_layout([doc_id], [doc_id, *known], published)
    return result.unmoved, result.duplicated


def test_only_the_old_path_is_unmoved():
    assert _check("p:42", {"concepts/42/overview.md"}) == (["p:42"], [])


def test_both_paths_are_duplicated_not_unmoved():
    published = {"concepts/42/overview.md", "concepts/p/42/overview.md"}
    assert _check("p:42", published) == ([], ["p:42"])


def test_the_new_path_or_neither_is_clean():
    assert _check("p:42", {"concepts/p/42/overview.md"}) == ([], [])
    assert _check("p:42", set()) == ([], [])


def test_an_old_path_that_is_anothers_new_path_is_ignored():
    """`local_files:notes/a.md` used to live where `notes:a.md` lives now."""
    published = {"concepts/notes/a/overview.md"}
    assert _check("local_files:notes/a.md", published, "notes:a.md") == ([], [])
    assert _check("local_files:notes/a.md", published) == (
        ["local_files:notes/a.md"],
        [],
    )
    both = published | {"concepts/local_files/notes/a/overview.md"}
    assert _check("local_files:notes/a.md", both, "notes:a.md") == ([], [])


def test_paths_are_compared_as_publishers_write_them():
    assert _check("p:a//b", {"concepts/a/b/overview.md"}) == (["p:a//b"], [])
    assert _check("p:a//b", {"concepts/p/a/b/overview.md"}) == ([], [])
    both = {"concepts/a/b/overview.md", "concepts/p/a/b/overview.md"}
    assert _check("p:a//b", both) == ([], ["p:a//b"])


def test_the_results_are_sorted_and_unique():
    published = {"concepts/1/overview.md", "concepts/2/overview.md"}
    result = check_layout(["p:2", "p:1", "p:2"], [], published)
    assert result.unmoved == ["p:1", "p:2"]
