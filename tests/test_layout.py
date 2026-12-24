"""The bundle layout before the system was in the path (architecture.md §5.4)."""

import pytest

from kbforge.layout import legacy_concept_path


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
