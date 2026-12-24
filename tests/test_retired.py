"""A changed `system` removes its old concepts in the request that adds the new
ones (architecture.md §7.5). Helpers are local: tests/ is not a package."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from kbforge import project_cli
from kbforge.__main__ import main
from kbforge.canonical import content_hash
from kbforge.models import (
    CanonicalDocument,
    ConnectorInfo,
    Cursor,
    FetchResult,
    ResourceAnchor,
)
from kbforge.pipeline import Planned, Published, plan, run
from kbforge.publishers._http import PublishError
from kbforge.publishers.dry_run import DryRunPublisher
from kbforge.retired import (
    Retired,
    after_run,
    read_retired,
    removable,
    retire,
    write_retired,
)

CATALOG = frozenset({"catalog"})
PRODUCTS = frozenset({"products"})
OLD = Retired(systems=["products"], doc_ids=["products:1", "products:2"])


# --- the rules -------------------------------------------------------------


def test_a_complete_move_removes_what_is_not_live():
    assert removable([OLD], CATALOG, {"products:2"}) == ["products:1"]


def test_an_ordinary_reset_removes_nothing_and_is_dropped():
    assert removable([OLD], PRODUCTS, set()) == []
    assert after_run([OLD], PRODUCTS, removed=False) == []


def test_a_partial_move_removes_nothing():
    assert removable([OLD], CATALOG | PRODUCTS, set()) == []


def test_an_empty_fetch_settles_nothing():
    assert removable([OLD], frozenset(), set()) == []
    assert after_run([OLD], frozenset(), removed=False) == [OLD]


def test_a_run_that_removed_nothing_yet_keeps_the_record():
    assert after_run([OLD], CATALOG, removed=False) == [OLD]


def test_published_removals_are_settled_and_not_repeated():
    (done,) = after_run([OLD], CATALOG, removed=True)
    assert done.settled and removable([done], CATALOG, set()) == []


def test_another_reset_reopens_what_was_settled():
    """The request was closed unmerged; reset must bring the removal back."""
    settled = OLD.model_copy(update={"settled": True})
    records = retire([settled], ["catalog"], ["catalog:1"])
    assert removable(records, CATALOG, set()) == ["products:1", "products:2"]


def test_a_second_reset_before_any_run_keeps_the_record():
    assert retire([OLD], [], []) == [OLD]


def test_the_record_round_trips(tmp_path):
    assert read_retired(tmp_path) == {}
    write_retired(tmp_path, {"h": [OLD], "empty": []})
    assert read_retired(tmp_path) == {"h": [OLD]}


# --- in a project ----------------------------------------------------------


@pytest.fixture
def at(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def requests(monkeypatch):
    """Every proposal published, in order."""
    seen = []
    real = DryRunPublisher.kbforge_publish

    def publish(self, change, config):
        seen.append(change)
        return real(self, change, config)

    monkeypatch.setattr(DryRunPublisher, "kbforge_publish", publish)
    return seen


def _docs(root: Path, name: str, *stems: str) -> None:
    (root / name).mkdir(exist_ok=True)
    for stem in stems:
        (root / name / f"{stem}.md").write_text(f"---\ntitle: {stem}\n---\n{stem}\n")


def _source(path: str, system: str, **extra) -> dict:
    config = {"path": path, "system": system}
    return {"connector": "local_files", "config": config, **extra}


def _project(root: Path, sources: dict) -> None:
    (root / "kbforge.yaml").write_text(
        yaml.safe_dump({"sources": sources}, sort_keys=False)
    )


def _state(root: Path) -> Path:
    return root / ".kbforge" / "state"


def _path(system: str, stem: str) -> str:
    return f"concepts/{system}/{stem}/overview.md"


def _published(monkeypatch, *paths: str) -> None:
    monkeypatch.setattr(
        DryRunPublisher, "kbforge_published_paths", lambda *a: frozenset(paths)
    )


def _renamed(root: Path, *stems: str, **extra) -> None:
    """`h` has run as `products`, was reset, and is now `catalog`."""
    _docs(root, "docs", *stems)
    _project(root, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    _project(root, {"h": _source("./docs", "catalog", **extra)})
    assert main(["run"]) == 1
    assert main(["reset", "h", "--yes"]) == 0


def test_one_request_adds_the_new_concepts_and_removes_the_old(at, requests, capsys):
    _renamed(at, "a", "b")
    capsys.readouterr()

    assert main(["plan"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("h  2 added, 0 modified, 2 removed, ")
    assert "would propose 2 concepts and 2 removals" in lines[0]
    assert "h    - products:a.md  removed with its old system" in lines
    before = read_retired(_state(at))
    assert not before["h"][0].settled

    assert main(["run"]) == 0
    change = requests[-1]
    old = [_path("products", "a"), _path("products", "b")]
    assert sorted(change.files) == [_path("catalog", "a"), _path("catalog", "b")]
    assert change.files_removed == old
    assert change.summary.claims_removed == old
    assert (
        "system 'products' was given up by this source: 2 concepts removed"
        in change.summary.grounding_notes
    )
    assert read_retired(_state(at))["h"][0].settled

    _docs(at, "docs", "c")
    assert main(["run"]) == 0
    assert requests[-1].files_removed == []


def test_a_document_deleted_before_the_reset_is_removed_too(at, requests):
    _docs(at, "docs", "a", "b")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    (at / "docs" / "b.md").unlink()
    _project(at, {"h": _source("./docs", "catalog")})
    assert main(["reset", "h", "--yes"]) == 0
    assert main(["run"]) == 0
    assert requests[-1].files_removed == [
        _path("products", "a"),
        _path("products", "b"),
    ]
    assert list(requests[-1].files) == [_path("catalog", "a")]


def test_an_ordinary_reset_removes_nothing(at, requests):
    _docs(at, "docs", "a", "b")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    assert main(["reset", "h", "--yes"]) == 0
    assert main(["run"]) == 0
    assert requests[-1].files_removed == []
    assert read_retired(_state(at)) == {}


def test_a_document_another_source_took_over_is_left_alone(at, requests):
    _renamed(at, "a", "b")
    _docs(at, "other", "a")
    _project(
        at,
        {"n": _source("./other", "products"), "h": _source("./docs", "catalog")},
    )
    assert main(["run"]) == 0
    assert [c.files_removed for c in requests[-2:]] == [[], [_path("products", "b")]]


def test_a_live_concept_at_the_same_path_is_left_alone(at, requests):
    """`a` and `a.md` render one path, so the ids differ and the file does not."""
    _renamed(at, "a", "b")
    records = read_retired(_state(at))
    records["h"][0].doc_ids.append("catalog:a")  # as if the systems had met
    write_retired(_state(at), records)
    assert main(["run"]) == 0
    assert _path("catalog", "a") in requests[-1].files
    assert _path("catalog", "a") not in requests[-1].files_removed


def test_only_the_last_chunk_removes_and_redo_brings_it_back(at, requests, capsys):
    _renamed(at, "a", "b", chunking={"max_concepts": 1})
    old = [_path("products", "a"), _path("products", "b")]
    capsys.readouterr()
    assert main(["plan"]) == 0
    assert " 0 removed, " in capsys.readouterr().out
    assert main(["run"]) == 0
    assert requests[-1].files_removed == []
    assert not read_retired(_state(at))["h"][0].settled

    assert main(["run"]) == 0
    assert requests[-1].files_removed == old
    assert read_retired(_state(at))["h"][0].settled

    assert main(["redo", "h"]) == 0
    assert not read_retired(_state(at))["h"][0].settled
    assert main(["run"]) == 0
    assert requests[-1].files_removed == old


def test_a_failed_publish_leaves_the_removal_to_do(at, requests, monkeypatch):
    _renamed(at, "a")

    def fail(self, change, config):
        raise PublishError("no")

    with monkeypatch.context() as m:
        m.setattr(DryRunPublisher, "kbforge_publish", fail)
        assert main(["run"]) == 1
    assert not read_retired(_state(at))["h"][0].settled
    assert main(["run"]) == 0
    assert requests[-1].files_removed == [_path("products", "a")]


def test_a_retired_concept_at_its_old_layout_path_is_refused(at, monkeypatch, capsys):
    _renamed(at, "a", "b")
    (at / "docs" / "b.md").unlink()  # so only the retired record knows of it
    _published(monkeypatch, "concepts/b/overview.md")
    capsys.readouterr()
    assert main(["run"]) == 1
    assert "[old-bundle-paths] concepts/b/overview.md: 1 concept of system " in (
        capsys.readouterr().out
    )


def test_only_what_is_published_is_claimed_as_removed(at, requests, monkeypatch):
    _renamed(at, "a", "b")
    _published(monkeypatch, _path("products", "b"), "README.md")
    assert main(["run"]) == 0
    assert requests[-1].files_removed == [_path("products", "b")]
    assert (
        "system 'products' was given up by this source: 1 concept removed"
        in requests[-1].summary.grounding_notes
    )


def test_an_empty_fetch_keeps_the_record(at, requests):
    _renamed(at, "a")
    (at / "docs" / "a.md").unlink()
    assert main(["run"]) == 0
    assert not read_retired(_state(at))["h"][0].settled
    _docs(at, "docs", "a")
    assert main(["run"]) == 0
    assert requests[-1].files_removed == [_path("products", "a")]


def test_resetting_a_dropped_source_names_the_folder_to_delete(at, capsys):
    _docs(at, "docs", "a")
    _docs(at, "keep", "k")
    keep = {"k": _source("./keep", "kept")}
    _project(at, {"h": _source("./docs", "products"), **keep})
    assert main(["run"]) == 0
    _project(at, keep)
    capsys.readouterr()
    assert main(["reset", "h", "--yes"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "h: removed 1 mirror document(s) and 1 state file(s)",
        "h: concepts/products/ stays in the bundle: delete that folder in the bundle "
        "repository",
    ]
    assert read_retired(_state(at)) == {}


def test_resetting_a_renamed_source_does_not_name_its_folder(at, capsys):
    _docs(at, "docs", "a")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    _project(at, {"new": _source("./docs", "products")})
    assert main(["reset", "h", "--yes"]) == 0
    assert "stays in the bundle" not in capsys.readouterr().out


def test_a_cancelled_reset_records_nothing(at, monkeypatch):
    _docs(at, "docs", "a")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert main(["reset", "h"]) == 0
    assert not (_state(at) / "retired.json").exists()


def test_an_interrupted_reset_has_already_recorded_the_documents(at, monkeypatch):
    _docs(at, "docs", "a")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0

    def killed(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(project_cli, "apply_reset", killed)
    with pytest.raises(KeyboardInterrupt):
        main(["reset", "h", "--yes"])
    (record,) = read_retired(_state(at))["h"]
    assert record.doc_ids == ["products:a.md"]


def test_an_unreadable_record_is_reported(at, capsys):
    _docs(at, "docs", "a")
    _project(at, {"h": _source("./docs", "products")})
    assert main(["run"]) == 0
    (_state(at) / "retired.json").write_text(json.dumps({"h": [{"bad": 1}]}))
    for argv in (["run"], ["plan"], ["reset", "h", "--yes"]):
        capsys.readouterr()
        assert main(argv) == 2
        assert "retired.json: " in capsys.readouterr().out


# --- a fetch that could not read everything --------------------------------


class _Partial:
    """`catalog` with some documents missing from the fetch."""

    def __init__(self, *native_ids: str, complete: bool):
        self.native_ids, self.complete = native_ids, complete

    def kbforge_connector_info(self):
        return ConnectorInfo(name="c", version="0", source_system="t")

    def kbforge_validate_config(self, config):
        return []

    def kbforge_fetch(self, config, cursor):
        return FetchResult(
            records=[], cursor=Cursor(connector="c"), complete=self.complete
        )

    def kbforge_normalize(self, records):
        docs = []
        for native_id in self.native_ids:
            doc = CanonicalDocument(
                anchor=ResourceAnchor(
                    system="catalog",
                    native_id=native_id,
                    retrieved_at=datetime(2024, 1, 1, tzinfo=UTC),
                    content_hash="",
                ),
                doc_id=f"catalog:{native_id}",
                title=native_id,
                text="t",
            )
            doc.anchor.content_hash = content_hash(doc)
            docs.append(doc)
        return docs


def test_an_incomplete_fetch_removes_nothing_yet_and_says_so(tmp_path, requests):
    common: dict[str, Any] = {
        "config": {},
        "mirror": str(tmp_path / "mirror"),
        "state_dir": str(tmp_path / "state"),
        "publish_config": {"out_dir": str(tmp_path / "out")},
        "retired": [OLD],
    }
    note = (
        "system 'products' was given up by this source, but this fetch was "
        "incomplete: 2 concepts are removed once one is complete"
    )
    planned = plan(
        _Partial("1", complete=False), DryRunPublisher(), grounds=False, **common
    )
    assert isinstance(planned, Planned)
    assert planned.retired == [] and planned.notes == [note]
    first = run(_Partial("1", complete=False), DryRunPublisher(), **common)
    assert isinstance(first, Published) and first.held
    assert first.notes == [note]
    assert requests[-1].files_removed == []
    assert note in requests[-1].summary.grounding_notes

    second = run(_Partial("1", "2", complete=True), DryRunPublisher(), **common)
    assert isinstance(second, Published) and not second.held
    assert requests[-1].files_removed == [
        _path("products", "1"),
        _path("products", "2"),
    ]


def test_a_reset_sources_live_concept_is_not_called_a_leftover(
    at, requests, monkeypatch
):
    """`all:guide/a.md` used to live where `guide:a.md` lives now, and `guide`
    has just been reset, so only its retired record knows that file."""
    (at / "all" / "guide").mkdir(parents=True)
    (at / "all" / "guide" / "a.md").write_text("---\ntitle: a\n---\na\n")
    _docs(at, "guide", "a")
    _project(at, {"all": _source("./all", "all"), "g": _source("./guide", "guide")})
    assert main(["run"]) == 0
    live = "concepts/guide/a/overview.md"
    _published(monkeypatch, live, "concepts/all/guide/a/overview.md")
    assert main(["reset", "g", "--yes"]) == 0
    (at / "all" / "guide" / "a.md").write_text("---\ntitle: a\n---\nnew\n")
    assert main(["run", "all"]) == 0
    assert not any(live in n for n in requests[-1].summary.grounding_notes)

    _published(monkeypatch, live)
    (at / "all" / "guide" / "a.md").write_text("---\ntitle: a\n---\nnewer\n")
    assert main(["plan", "all"]) == 0
    assert main(["run", "all"]) == 0
