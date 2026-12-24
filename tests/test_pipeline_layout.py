"""`run()` refuses to publish beside files at the pre-0.18.0 bundle paths
(architecture.md §5.4). Helpers are local: tests/ is not a package."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbforge.canonical import content_hash
from kbforge.chunking import ChunkingConfig
from kbforge.hookspecs import PublisherSpec
from kbforge.models import (
    CanonicalDocument,
    ConnectorInfo,
    Cursor,
    FetchResult,
    ProposedChange,
    ResourceAnchor,
)
from kbforge.pipeline import Aborted, NoOp, Planned, Published, plan, run
from kbforge.publishers._http import ForgeError, TreeListingTruncatedError
from kbforge.publishers.dry_run import DryRunPublisher

OLD = "concepts/42/overview.md"
NEW = "concepts/products/42/overview.md"


def _doc(
    native_id: str, *, system: str = "products", text: str = "t", deleted: bool = False
) -> CanonicalDocument:
    doc = CanonicalDocument(
        anchor=ResourceAnchor(
            system=system,
            native_id=native_id,
            retrieved_at=datetime(2024, 1, 1, tzinfo=UTC),
            content_hash="",
        ),
        doc_id=f"{system}:{native_id}",
        title=native_id,
        text=text,
        deleted=deleted,
    )
    doc.anchor.content_hash = content_hash(doc)
    return doc


class _Connector:
    def __init__(self, docs):
        self.docs = docs

    def kbforge_connector_info(self):
        return ConnectorInfo(name="c", version="0.1.0", source_system="t")

    def kbforge_validate_config(self, config):
        return []

    def kbforge_fetch(self, config, cursor):
        return FetchResult(records=[], cursor=Cursor(connector="c"))

    def kbforge_normalize(self, records):
        return self.docs


class _NoHook:
    def __init__(self):
        self.changes: list[ProposedChange] = []

    def kbforge_publisher_info(self):
        return ConnectorInfo(name="rec", version="0.1.0", source_system="t")

    def kbforge_publish(self, change, config):
        self.changes.append(change)
        return f"recorded://{len(self.changes)}"


class _Publisher(_NoHook):
    """`published` is what the repository holds; an exception is raised."""

    def __init__(self, *published: str, raises: Exception | None = None):
        super().__init__()
        self.published = frozenset(published)
        self.raises = raises
        self.asked: list[str] = []

    def kbforge_published_paths(self, branch_hint, config):
        self.asked.append(branch_hint)
        if self.raises is not None:
            raise self.raises
        return self.published

    def kbforge_open_request(self, branch_hint, config):
        return None


class _MustNotSynthesize:
    def synthesize(self, *a, **kw):
        raise AssertionError("a refusal must cost no tokens")


def _args(root: Path, **kw):
    return {
        "config": {},
        "mirror": str(root / "mirror"),
        "state_dir": str(root / "state"),
        "publish_config": {},
        **kw,
    }


def _run(root, docs, publisher, **kw):
    return run(_Connector(docs), publisher, **_args(root, **kw))


def _tree(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_file_at_the_old_path_stops_the_run_before_synthesis(tmp_path):
    publisher = _Publisher(OLD)
    result = _run(tmp_path, [_doc("42")], publisher, synthesizer=_MustNotSynthesize())
    assert isinstance(result, Aborted)
    (failure,) = result.failures
    assert failure.law == "old-bundle-paths"
    assert failure.concept_path == OLD
    assert failure.message == (
        "1 concept of system 'products' is still published at a path kbforge no "
        f"longer writes (this one is now {NEW})"
    )
    assert publisher.asked == ["sync/products"]
    assert publisher.changes == []
    assert _tree(tmp_path) == {}


def test_the_count_and_the_example_are_per_system(tmp_path):
    docs = [_doc("42"), _doc("7"), _doc("app", system="apps")]
    publisher = _Publisher(
        OLD, "concepts/7/overview.md", "concepts/app/overview.md", "README.md"
    )
    result = _run(tmp_path, docs, publisher)
    assert isinstance(result, Aborted)
    apps, products = result.failures
    assert apps.message.startswith("1 concept of system 'apps' is still")
    assert products.message == (
        "2 concepts of system 'products' are still published at paths kbforge no "
        f"longer writes (this one is now {NEW})"
    )


def test_an_unmoved_neighbour_stops_a_run_that_changes_another_document(tmp_path):
    """Checked over the system, not the change: publishing one new path is
    enough to mix the bundle."""
    docs = [_doc("42"), _doc("7")]
    assert isinstance(_run(tmp_path, docs, _Publisher()), Published)
    changed = [_doc("42"), _doc("7", text="new")]
    result = _run(tmp_path, changed, _Publisher(OLD))
    assert isinstance(result, Aborted)
    assert result.failures[0].concept_path == OLD


def test_an_unmoved_document_missing_from_an_incremental_fetch_counts(tmp_path):
    assert isinstance(_run(tmp_path, [_doc("42"), _doc("7")], _Publisher()), Published)
    result = _run(tmp_path, [_doc("7", text="new")], _Publisher(OLD))
    assert isinstance(result, Aborted)


def test_a_tombstone_for_an_unmoved_concept_is_refused(tmp_path):
    """Its removal would name the new path, and the old file would stay."""
    _run(tmp_path, [_doc("42")], _Publisher())
    result = _run(tmp_path, [_doc("42", deleted=True)], _Publisher(OLD))
    assert isinstance(result, Aborted)


def test_a_backlogged_unmoved_document_is_refused_with_the_first_chunk(tmp_path):
    result = _run(
        tmp_path,
        [_doc("1"), _doc("42")],
        _Publisher(OLD),
        chunking=ChunkingConfig(max_concepts=1),
    )
    assert isinstance(result, Aborted)


def test_a_noop_run_asks_nothing(tmp_path):
    _run(tmp_path, [_doc("42")], _Publisher())
    publisher = _Publisher(OLD)
    assert isinstance(_run(tmp_path, [_doc("42")], publisher), NoOp)
    assert publisher.asked == []


def test_a_migrated_bundle_publishes_without_a_note(tmp_path):
    publisher = _Publisher(NEW)
    result = _run(tmp_path, [_doc("42")], publisher)
    assert isinstance(result, Published) and result.notes == []
    assert publisher.changes[0].summary.grounding_notes == []


def test_both_copies_publish_with_a_note_naming_the_old_one(tmp_path):
    """An older kbforge wrote after the migration. The right file is updated."""
    publisher = _Publisher(OLD, NEW)
    assert isinstance(_run(tmp_path, [_doc("42")], publisher), Published)
    assert (
        f"{OLD}: probably an older copy of {NEW}; delete it if its first source "
        "is products:42" in publisher.changes[0].summary.grounding_notes
    )


@pytest.mark.parametrize(
    "publisher, reason",
    [
        (_NoHook(), "publisher 'rec' cannot list published files"),
        (
            _Publisher(raises=TreeListingTruncatedError("too many files")),
            "too many files",
        ),
    ],
)
def test_a_check_that_cannot_run_says_so_and_publishes(tmp_path, publisher, reason):
    result = _run(tmp_path, [_doc("42")], publisher)
    assert isinstance(result, Published)
    note = f"could not check the bundle for files at old paths: {reason}"
    assert result.notes == [note]
    assert note in publisher.changes[0].summary.grounding_notes


class _InheritsTheSpec(PublisherSpec):
    """Predates the hook, so it inherits the spec's default."""

    def kbforge_publisher_info(self):
        return ConnectorInfo(name="old", version="0", source_system="t")

    def kbforge_validate_publish_config(self, config):
        return []

    def kbforge_publish(self, change, config):
        return "recorded://1"


def test_an_inherited_spec_default_counts_as_no_hook(tmp_path):
    result = _run(tmp_path, [_doc("42")], _InheritsTheSpec())
    assert isinstance(result, Published)
    assert result.notes and "publisher 'old' cannot list" in result.notes[0]


def test_another_forge_error_is_not_swallowed(tmp_path):
    publisher = _Publisher(raises=ForgeError(401, "u", "bad token"))
    with pytest.raises(ForgeError):
        _run(tmp_path, [_doc("42")], publisher)
    assert publisher.changes == [] and _tree(tmp_path) == {}


def test_a_dry_run_first_does_not_settle_the_question(tmp_path):
    dry = {"publish_config": {"out_dir": str(tmp_path / "out")}}
    first = _run(tmp_path, [_doc("42")], DryRunPublisher(), **dry)
    assert isinstance(first, Published) and first.notes == []
    result = _run(tmp_path, [_doc("42", text="new")], _Publisher(OLD))
    assert isinstance(result, Aborted)


def test_a_reverted_migration_is_noticed(tmp_path):
    assert isinstance(_run(tmp_path, [_doc("42")], _Publisher(NEW)), Published)
    result = _run(tmp_path, [_doc("42", text="new")], _Publisher(OLD))
    assert isinstance(result, Aborted)


def test_plan_gives_runs_verdict_and_writes_nothing(tmp_path):
    p = plan(
        _Connector([_doc("42")]), _Publisher(OLD), grounds=False, **_args(tmp_path)
    )
    r = _run(tmp_path, [_doc("42")], _Publisher(OLD))
    assert isinstance(p, Aborted) and p == r
    assert _tree(tmp_path) == {}


def test_plan_without_credentials_does_not_ask(tmp_path):
    publisher = _Publisher(OLD)
    p = plan(
        _Connector([_doc("42")]),
        publisher,
        grounds=False,
        check_open_requests=False,
        **_args(tmp_path),
    )
    assert isinstance(p, Planned) and p.notes == []
    assert publisher.asked == []


def test_another_systems_concept_at_the_old_path_is_not_a_leftover(tmp_path):
    """Known from the mirror: this run never fetched the other system."""
    _run(tmp_path, [_doc("a", system="notes")], _Publisher())
    publisher = _Publisher("concepts/notes/a/overview.md")
    result = _run(tmp_path, [_doc("notes/a.md", system="files")], publisher)
    assert isinstance(result, Published)
    assert publisher.changes[0].summary.grounding_notes == []
