"""`kbforge migrate-paths`: a bundle from the pre-0.18.0 paths to the paths with
the system in them (architecture.md §5.4)."""

import re
from pathlib import Path

import pytest
import yaml

from kbforge import grounding, links, llm_synthesizer, pipeline, synthesize
from kbforge.connectors.local_files import LocalFilesConnector
from kbforge.layout import legacy_concept_path
from kbforge.links import LinksConfig
from kbforge.migrate import Migration, owner_id, plan_migration
from kbforge.pipeline import Published, run
from kbforge.publishers.dry_run import DryRunPublisher
from kbforge.related import MARKER, render_section
from kbforge.synthesize import concept_path


def _concept(
    doc_id: str,
    links: list[str] | None = None,
    *,
    body: str = "Body.",
    extra: str = "",
) -> bytes:
    """A concept as kbforge writes it; `links` are paths."""
    front: dict = {
        "type": "concept",
        "title": doc_id,
        "sources": [{"id": doc_id, "resource": doc_id}],
    }
    if links:
        front["links"] = links
    head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
    text = f"---\n{head}{extra}---\n\n# {doc_id}\n\n{body}\n"
    if links:
        text += "\n" + render_section(links, dict.fromkeys(links, "T"), {})
    return text.encode()


def _old(*doc_ids: str) -> dict[str, bytes]:
    return {legacy_concept_path(i): _concept(i) for i in doc_ids}


def _apply(files: dict[str, bytes], m: Migration) -> dict[str, bytes]:
    out = {m.moves.get(p, p): data for p, data in files.items()}
    assert len(out) == len(files), "a move overwrote a file"
    return {**out, **m.rewrites}


def _clean(m: Migration) -> None:
    assert (m.leftovers, m.mentions, m.problems) == ([], [], [])


P42, N42 = legacy_concept_path("p:42"), concept_path("p:42")
P7, N7 = legacy_concept_path("p:7"), concept_path("p:7")


# --- the whole thing -------------------------------------------------------


@pytest.fixture
def old_layout(monkeypatch):
    for module in (synthesize, pipeline, links, grounding, llm_synthesizer):
        monkeypatch.setattr(module, "concept_path", legacy_concept_path)
    return monkeypatch


def _publish(src: Path, out: Path) -> dict[str, bytes]:
    """Two sources linked to each other, as a real run renders them."""
    editorial = LinksConfig.model_validate(
        {"links": {"b:two.md": [{"to": "a:one.md", "note": "why", "symmetric": True}]}}
    )
    files: dict[str, bytes] = {}
    # b first, so a's run sees it; b again, so its link to a resolves.
    for i, system in enumerate(("b", "a", "b")):
        result = run(
            LocalFilesConnector(),
            DryRunPublisher(),
            config={"path": str(src / system), "system": system},
            mirror=str(out / "mirror"),
            state_dir=str(out / "state"),
            publish_config={"out_dir": str(out / str(i))},
            links_config=editorial,
        )
        assert isinstance(result, Published)
        root = Path(result.url)
        files |= {
            str(p.relative_to(root)): p.read_bytes() for p in root.rglob("overview.md")
        }
    return files


def _order_free(content: bytes) -> tuple:
    """kbforge sorts links by path, and paths change; everything else must not."""
    head, _, body = content.decode().partition("\n---\n")
    front = yaml.safe_load(head.removeprefix("---\n"))
    bullets = sorted(re.findall(r"(?m)^- \[.*$", body))
    rest = re.sub(r"(?m)^- (\[.*|concepts/.*)$", "", content.decode())
    return sorted(front.get("links", [])), bullets, rest


def test_a_migrated_bundle_equals_a_fresh_one(tmp_path, old_layout):
    src = tmp_path / "src"
    for system, name, text in (
        ("a", "one", "---\ntitle: One\nrelations: ['a:deep/er.md']\n---\nOne.\n"),
        ("a", "deep/er", "---\ntitle: Er\n---\nDeep.\n"),
        ("b", "two", "---\ntitle: Two\nfamily: MOTIX\n---\nTwo.\n"),
    ):
        path = src / system / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
    before = _publish(src, tmp_path / "old")
    old_layout.undo()
    fresh = _publish(src, tmp_path / "new")

    assert "concepts/one/overview.md" in before
    m = plan_migration(before)
    _clean(m)
    migrated = _apply(before, m)
    assert set(migrated) == set(fresh)
    assert {p: _order_free(c) for p, c in migrated.items()} == {
        p: _order_free(c) for p, c in fresh.items()
    }
    assert m.concepts == 3 and m.links > 0
    linked = migrated["concepts/a/one/overview.md"].decode()
    assert "concepts/b/two/overview.md" in linked


def test_a_second_run_finds_nothing():
    files = _old("p:42", "p:7")
    files[P42] = _concept("p:42", [P7])
    done = _apply(files, plan_migration(files))
    m = plan_migration(done)
    _clean(m)
    assert (m.moves, m.rewrites, m.concepts, m.links) == ({}, {}, 0, 0)


# --- which file is which ---------------------------------------------------


def test_owner_id_reads_sources_then_the_pre_0_5_resource_list():
    assert owner_id({"sources": [{"id": "p:42"}, {"id": "web:a"}]}) == "p:42"
    assert owner_id({"resource": [{"system": "p", "native_id": "42"}]}) == "p:42"
    assert owner_id({"resource": "https://x"}) is None
    assert owner_id({"title": "x"}) is None
    assert owner_id({"sources": []}) is None
    assert owner_id({"sources": [{"resource": "https://x"}]}) is None


def test_a_pre_0_5_concept_moves():
    content = (
        b"---\ntype: concept\nresource:\n- system: p\n  native_id: '42'\n"
        b"  url: null\n---\n\n# X\n"
    )
    m = plan_migration({P42: content})
    _clean(m)
    assert m.moves == {P42: N42}


def test_an_id_published_at_its_normalized_path_moves():
    m = plan_migration({"concepts/a/b/overview.md": _concept("p:a//b")})
    _clean(m)
    assert m.moves == {"concepts/a/b/overview.md": "concepts/p/a/b/overview.md"}


def test_an_old_path_that_is_anothers_new_path_is_not_overwritten():
    shared = "concepts/notes/a/overview.md"
    files = {
        shared: _concept("local_files:notes/a.md"),
        "concepts/a/overview.md": _concept("notes:a.md", [shared]),
    }
    m = plan_migration(files)
    _clean(m)
    assert m.moves == {
        shared: "concepts/local_files/notes/a/overview.md",
        "concepts/a/overview.md": shared,
    }
    out = _apply(files, m)
    assert b"id: notes:a.md" in out[shared]
    # The link meant the concept that was at that path, not the one there now.
    assert b"- concepts/local_files/notes/a/overview.md\n" in out[shared]


def test_a_destination_held_by_another_document_is_a_problem():
    files = {**_old("p:42"), N42: _concept("other:thing")}
    m = plan_migration(files)
    assert m.problems == [
        f"{P42} cannot move to {N42}: another file is there and is not moving"
    ]


def test_both_copies_of_one_id_are_left_for_a_person():
    files = {**_old("p:42"), N42: _concept("p:42"), P7: _concept("p:7", [P42])}
    m = plan_migration(files)
    assert m.moves == {P7: N7}
    assert m.leftovers == [f"{P42}: {N42} exists too; delete one of them"]
    assert f"- {N42}\n".encode() in m.rewrites[N7]
    assert m.problems == []


def test_files_kbforge_cannot_identify_are_left_and_listed():
    files = {
        "concepts/hand/overview.md": b"---\ntitle: Mine\n---\n",
        "concepts/plain/overview.md": b"no frontmatter\n",
        "concepts/bad/overview.md": b"---\n: : :\n- x\n---\n",
        "concepts/bin/overview.md": b"\xff\xfe\x00",
        "concepts/lost/overview.md": _concept("p:42"),
    }
    m = plan_migration(files)
    assert m.moves == {} and m.problems == []
    assert m.leftovers == [
        "concepts/bad/overview.md: no kbforge id in its frontmatter",
        "concepts/bin/overview.md: no kbforge id in its frontmatter",
        "concepts/hand/overview.md: no kbforge id in its frontmatter",
        f"concepts/lost/overview.md: holds p:42, which belongs at {N42}",
        "concepts/plain/overview.md: no kbforge id in its frontmatter",
    ]


# --- the other files in a concept's folder ---------------------------------


def test_other_files_move_with_the_nearest_concept_above():
    files = {
        **_old("p:42", "p:42/7"),
        "concepts/42/img/a.png": b"\x89PNG",
        "concepts/42/7/notes.txt": b"n",
        "concepts/notes.txt": b"n",
        "assets/logo.png": b"\x89PNG",
    }
    m = plan_migration(files)
    _clean(m)
    assert m.moves == {
        P42: N42,
        "concepts/42/7/overview.md": "concepts/p/42/7/overview.md",
        "concepts/42/img/a.png": "concepts/p/42/img/a.png",
        "concepts/42/7/notes.txt": "concepts/p/42/7/notes.txt",
    }
    assert m.concepts == 2


def test_files_beside_a_concept_that_stays_stay_too():
    files = {**_old("p:42"), N42: _concept("p:42"), "concepts/42/a.png": b"\x89"}
    assert plan_migration(files).moves == {}


def test_a_file_where_a_destination_folder_must_go_is_a_problem():
    m = plan_migration({**_old("p:42"), "concepts/p": b"a file"})
    assert m.problems == [
        f"{P42} cannot move to {N42}: concepts/p is a file, not a folder"
    ]


# --- rewriting links -------------------------------------------------------


def test_only_the_link_entries_change():
    """Everything a person added survives byte for byte."""
    extra = (
        "# a comment\nx-team:   {a: 1,   b: [2,3]}  # odd spacing\nnote: >-\n  folded\n"
    )
    body = "Hand  edited.\t\n\n\n* list"
    files = {**_old("p:7"), P42: _concept("p:42", [P7], extra=extra, body=body)}
    m = plan_migration(files)
    _clean(m)
    assert m.rewrites == {N42: files[P42].replace(P7.encode(), N7.encode())}
    assert m.links == 2


def test_flow_style_quotes_and_foreign_entries_keep_their_form():
    front = (
        f"links: ['{P7}', \"https://x.example/y\", concepts/gone/overview.md]\nz: 1\n"
    )
    content = f"---\nsources: [{{id: 'p:42'}}]\n{front}---\nB\n".encode()
    m = plan_migration({**_old("p:7"), P42: content})
    assert m.rewrites[N42].decode() == content.decode().replace(f"'{P7}'", N7)


def test_an_aliased_link_entry_is_rewritten_once():
    content = (
        f"---\nsources: [{{id: 'p:42'}}]\nmain: &m {P7}\nlinks: [*m, *m]\n---\n"
    ).encode()
    m = plan_migration({**_old("p:7"), P42: content})
    # The anchor sits in a key that is not `links`, so nothing may touch it.
    assert m.problems == [
        f"{P42}: its links could not be rewritten without changing other keys"
    ]


@pytest.mark.parametrize("native", ["C# tips", "100%", "a b", "größe", "x: y"])
def test_awkward_ids_are_raw_in_links_and_encoded_in_the_section(native):
    doc_id = f"p:{native}"
    files = {**_old(doc_id), P42: _concept("p:42", [legacy_concept_path(doc_id)])}
    m = plan_migration(files)
    _clean(m)
    assert m.rewrites[N42] == _concept("p:42", [concept_path(doc_id)])


def test_crlf_and_a_byte_order_mark_survive():
    content = b"\xef\xbb\xbf" + _concept("p:42", [P7]).replace(b"\n", b"\r\n")
    m = plan_migration({**_old("p:7"), P42: content})
    _clean(m)
    assert m.rewrites[N42] == content.replace(P7.encode(), N7.encode())


def test_a_concept_moved_earlier_still_gets_its_links_rewritten():
    m = plan_migration({**_old("p:7"), N42: _concept("p:42", [P7])})
    _clean(m)
    assert m.moves == {P7: N7}
    assert m.rewrites == {N42: _concept("p:42", [N7])}


def test_only_the_last_marker_is_kbforges_section():
    quoted = f"```\n{MARKER}\n- [T](/{P7})\n```"
    files = {**_old("p:7"), P42: _concept("p:42", [P7], body=quoted)}
    m = plan_migration(files)
    text = m.rewrites[N42].decode()
    assert f"```\n{MARKER}\n- [T](/{P7})\n```" in text
    assert text.endswith(f"- [T](/{N7})\n")
    line = files[P42].decode()[: files[P42].decode().index("- [T]")].count("\n") + 1
    assert m.mentions == [f"{N42}:{line}: - [T](/{P7})"]


def test_every_entry_of_a_longer_list_is_rewritten():
    old = [legacy_concept_path(f"p:{n}") for n in ("1", "22", "333")]
    files = {**_old("p:1", "p:22", "p:333"), P42: _concept("p:42", old)}
    m = plan_migration(files)
    _clean(m)
    new = [concept_path(f"p:{n}") for n in ("1", "22", "333")]
    assert m.rewrites == {N42: _concept("p:42", new)}


def test_a_link_kbforge_wrote_with_a_doubled_slash_is_rewritten():
    """`links` holds the raw path, while the file sits at the normalized one."""
    files = {
        "concepts/a/b/overview.md": _concept("p:a//b"),
        P42: _concept("p:42", [legacy_concept_path("p:a//b")]),
    }
    m = plan_migration(files)
    _clean(m)
    assert m.rewrites == {N42: _concept("p:42", [concept_path("p:a//b")])}


# --- what is reported ------------------------------------------------------


def test_other_mentions_of_an_old_path_are_reported_not_edited():
    files = {
        **_old("p:7"),
        P42: _concept("p:42", body=f"See [seven](/{P7}).", extra=f"see: {P7}\n"),
        "README.md": f"# KB\n\nStart at https://f.example/kb/blob/main/{P7}\n".encode(),
        "index.md": f"- [7]({P7})\n- [42]({P42})\n".encode(),
        "logo.png": b"\x89PNG\x00" + P7.encode(),
    }
    m = plan_migration(files)
    assert m.rewrites == {}
    assert m.mentions == [
        "README.md:3: Start at https://f.example/kb/blob/main/" + P7,
        f"{N42}:7: see: {P7}",
        f"{N42}:12: See [seven](/{P7}).",
        "index.md: run `okfquery index` again",
    ]


def test_a_mention_after_the_bare_folder_name_is_reported():
    files = {**_old("p:42"), "README.md": f"Under concepts/, e.g. {P42}\n".encode()}
    assert plan_migration(files).mentions == [
        f"README.md:1: Under concepts/, e.g. {P42}"
    ]


def test_a_mention_of_a_moved_image_is_reported():
    files = {
        **_old("p:42"),
        "concepts/42/a.png": b"\x89PNG",
        "README.md": b"![x](/concepts/42/a.png)\n",
    }
    assert plan_migration(files).mentions == ["README.md:1: ![x](/concepts/42/a.png)"]


def test_an_encoded_mention_is_reported():
    old = legacy_concept_path("p:C# x")
    files = {**_old("p:C# x"), "README.md": b"[c](/concepts/C%23%20x/overview.md)\n"}
    assert old == "concepts/C# x/overview.md"
    assert plan_migration(files).mentions == [
        "README.md:1: [c](/concepts/C%23%20x/overview.md)"
    ]


def test_a_relative_link_the_move_breaks_is_reported():
    body = (
        "![ok](img/a.png)\n[sibling](../7/overview.md)\n[ref](../../ref/x.md#top)\n"
        "[other](../9/overview.md)\n[dead](../nowhere.md)\n[web](https://x.example)\n"
        "[frag](#here)"
    )
    files = {
        **_old("p:7", "q:9"),
        P42: _concept("p:42", body=body),
        "concepts/42/img/a.png": b"\x89PNG",
        "ref/x.md": b"x",
    }
    m = plan_migration(files)
    assert m.mentions == [
        f"{N42}:13: relative link ../../ref/x.md#top no longer resolves",
        f"{N42}:14: relative link ../9/overview.md no longer resolves",
    ]


def test_a_relative_link_that_now_reaches_another_file_is_reported():
    files = {
        P42: _concept("p:42", body="[x](../7/overview.md)"),
        P7: _concept("q:7"),
        N7: _concept("p:7"),
    }
    assert plan_migration(files).mentions == [
        f"{N42}:11: relative link ../7/overview.md no longer resolves"
    ]


def test_a_mention_of_a_path_that_now_holds_another_concept_is_reported():
    """The link still opens, but on the wrong concept. The links kbforge itself
    rewrote to that path are right and are not reported."""
    shared = "concepts/notes/a/overview.md"
    files = {
        shared: _concept("local_files:notes/a.md"),
        "concepts/a/overview.md": _concept("notes:a.md"),
        P42: _concept("p:42", ["concepts/a/overview.md"]),
        "README.md": f"[a](/{shared})\n".encode(),
    }
    m = plan_migration(files)
    assert f"- {shared}\n".encode() in m.rewrites[N42]
    assert m.mentions == [f"README.md:1: [a](/{shared})"]
