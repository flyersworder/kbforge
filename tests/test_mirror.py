import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbforge.mirror import commit, diff, load_all
from kbforge.models import CanonicalDocument, ResourceAnchor

NOW = datetime(2026, 7, 19, tzinfo=UTC)


def _doc(doc_id="s:a", chash="h1", deleted=False):
    anchor = ResourceAnchor(
        system="s", native_id=doc_id.split(":")[1], retrieved_at=NOW, content_hash=chash
    )
    return CanonicalDocument(
        anchor=anchor, doc_id=doc_id, title="T", text="body", deleted=deleted
    )


def test_all_new_docs_are_added(tmp_path: Path):
    cs = diff(tmp_path, [_doc("s:a"), _doc("s:b")])
    assert cs.added == ["s:a", "s:b"]
    assert cs.is_noop is False


def test_diff_is_read_only(tmp_path: Path):
    diff(tmp_path, [_doc("s:a")])
    assert list(tmp_path.iterdir()) == []  # diff must NOT write


def test_committed_docs_are_unchanged_next_run(tmp_path: Path):
    docs = [_doc("s:a", "h1")]
    commit(tmp_path, docs)
    cs = diff(tmp_path, docs)
    assert cs.is_noop is True
    assert cs.unchanged_count == 1


def test_content_change_is_modified(tmp_path: Path):
    commit(tmp_path, [_doc("s:a", "h1")])
    cs = diff(tmp_path, [_doc("s:a", "h2")])
    assert cs.modified == ["s:a"]


def test_tombstone_removes_only_if_present(tmp_path: Path):
    commit(tmp_path, [_doc("s:a", "h1")])
    cs = diff(tmp_path, [_doc("s:a", deleted=True)])
    assert cs.removed == ["s:a"]
    # a tombstone for an unknown doc is not a removal
    cs2 = diff(tmp_path, [_doc("s:ghost", deleted=True)])
    assert cs2.removed == []


def test_commit_deletes_tombstoned(tmp_path: Path):
    commit(tmp_path, [_doc("s:a", "h1")])
    commit(tmp_path, [_doc("s:a", deleted=True)])
    assert diff(tmp_path, [_doc("s:a", "h1")]).added == ["s:a"]  # gone from mirror


def test_load_all_returns_every_stored_document(tmp_path):
    mirror = tmp_path / "mirror"
    commit(mirror, [_doc("sys:a", "A"), _doc("sys:b", "B")])

    docs = load_all(mirror)

    assert [d.doc_id for d in docs] == ["sys:a", "sys:b"]


def test_load_all_is_empty_for_a_missing_mirror(tmp_path):
    assert load_all(tmp_path / "does-not-exist") == []


def test_load_all_omits_documents_retired_by_a_tombstone(tmp_path):
    mirror = tmp_path / "mirror"
    commit(mirror, [_doc("sys:a", "A"), _doc("sys:b", "B")])
    commit(mirror, [_doc("sys:a", "A", deleted=True)])

    assert [d.doc_id for d in load_all(mirror)] == ["sys:b"]


def test_commit_never_writes_a_slot_in_place(tmp_path: Path):
    """#29: a crash mid-write must leave the old slot or the new one. A reader
    holding the old file open sees it whole, which an in-place write breaks."""
    commit(tmp_path, [_doc("s:a", "h1")])
    [slot] = tmp_path.glob("*.json")
    before = slot.read_text("utf-8")
    with slot.open(encoding="utf-8") as reader:
        commit(tmp_path, [_doc("s:a", "h2")])
        assert reader.read() == before
    assert slot.read_text("utf-8") != before


def test_a_failed_slot_write_keeps_the_old_slot_and_leaves_no_debris(
    tmp_path: Path, monkeypatch
):
    commit(tmp_path, [_doc("s:a", "h1")])

    def crash(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("os.replace", crash)
    with pytest.raises(OSError, match="disk full"):
        commit(tmp_path, [_doc("s:a", "h2")])
    assert [d.anchor.content_hash for d in load_all(tmp_path)] == ["h1"]
    assert len(list(tmp_path.iterdir())) == 1


def test_a_slot_keeps_the_permissions_the_umask_allows(tmp_path: Path):
    """`mkstemp` would make it 0600, and a state directory shared between users
    or restored from a CI cache would stop being readable."""
    old = os.umask(0o022)
    try:
        commit(tmp_path, [_doc("s:a", "h1")])
    finally:
        os.umask(old)
    [slot] = tmp_path.glob("*.json")
    assert slot.stat().st_mode & 0o777 == 0o644
