"""`kbforge migrate-paths`: a bundle from the pre-0.18.0 paths to the paths with
the system in them (architecture.md §5.4)."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from kbforge import grounding, links, llm_synthesizer, migrate, pipeline, synthesize
from kbforge.__main__ import main
from kbforge.connectors.local_files import LocalFilesConnector
from kbforge.layout import legacy_concept_path
from kbforge.links import LinksConfig
from kbforge.migrate import Migration, _blocked, owner_id, plan_migration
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
        ("a", "one", "---\ntitle: One\nrelations: ['deep/er.md']\n---\nOne.\n"),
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
    assert "concepts/a/deep/er/overview.md" in linked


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
    assert owner_id({"sources": [{"id": "not-ours"}]}) is None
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
        "concepts/bad/overview.md: its frontmatter could not be parsed",
        "concepts/bin/overview.md: no kbforge id in its frontmatter",
        "concepts/hand/overview.md: no kbforge id in its frontmatter",
        f"concepts/lost/overview.md: holds p:42, which belongs at {N42}",
        "concepts/plain/overview.md: no kbforge id in its frontmatter",
    ]


@pytest.mark.parametrize(
    "system",
    [
        "..",
        ".",
        "",
        " ",
        "../..",
        "a/b",
        "a\\b",
        "a\0b",
        ".git",
        ".GIT",
        ".git. ",
        "git~1",
        ".g\u200cit",
    ],
)
def test_an_id_whose_system_is_not_a_folder_name_moves_nothing(system):
    """The id is file content, so anyone who can edit the bundle chooses it."""
    # YAML can escape a NUL; one in the body would make the file binary.
    concept = _concept(f"{system}:42").replace(b"\0", b"")
    files = {P42: concept, "concepts/42/a.png": b"\x89"}
    m = plan_migration(files)
    assert (m.moves, m.rewrites, m.problems) == ({}, {}, [])
    assert m.leftovers == [f"{P42}: the system in its id cannot be a folder name"]


def test_an_id_without_a_native_part_does_not_claim_the_whole_folder():
    """With `.git:` these three would have become a repository of their own."""
    files = {
        "concepts/overview.md": _concept(".git:"),
        "concepts/HEAD": b"ref: refs/heads/main\n",
        "concepts/config": b"[core]\n\tfsmonitor = ./x\n",
    }
    m = plan_migration(files)
    assert (m.moves, m.problems) == ({}, [])
    assert plan_migration({"concepts/overview.md": _concept("p: ")}).moves == {}


def test_blocked_refuses_what_would_escape_or_overwrite():
    """Behind the id check: whatever produced the moves, these never run."""
    moves = {
        "concepts/1": "outside",
        "concepts/2": "concepts/../../x",
        "concepts/3": "/etc/x",
        "concepts/4": "concepts/p/same",
        "concepts/5": "concepts/p/same",
        "concepts/6": "concepts/p/same/below",
        "concepts/7": "concepts/p/.Git/config",
    }
    assert _blocked(moves, dict.fromkeys(moves, b"")) == [
        "concepts/1 cannot move to outside: that is outside concepts/",
        "concepts/2 cannot move to concepts/../../x: that is outside concepts/",
        "concepts/3 cannot move to /etc/x: that is outside concepts/",
        "concepts/5 cannot move to concepts/p/same: concepts/4 moves there too",
        "concepts/6 cannot move to concepts/p/same/below: concepts/p/same is a "
        "file, not a folder",
        "concepts/7 cannot move to concepts/p/.Git/config: git reserves that name",
    ]


@pytest.mark.parametrize(
    "line",
    [
        "reviewed: 2024-02-30",
        "at: 2024-02-20 25:00:00",
        "x: " + "[" * 3000,
        "x: !mine 1",
    ],
)
def test_a_value_yaml_cannot_read_leaves_that_file_only(line):
    files = {**_old("p:7"), P42: _concept("p:42", extra=line + "\n")}
    m = plan_migration(files)
    assert m.moves == {P7: N7} and m.problems == []
    assert m.leftovers == [f"{P42}: its frontmatter could not be parsed"]


def test_a_rerun_repairs_links_to_a_file_moved_by_hand():
    """The first run could not follow a link to a file it could not identify."""
    files = {N42: _concept("p:42", [P7]), N7: _concept("p:7")}
    m = plan_migration(files)
    _clean(m)
    assert m.moves == {}
    assert m.rewrites == {N42: _concept("p:42", [N7])}


def test_a_link_to_an_old_path_in_use_again_is_not_repaired():
    shared = "concepts/notes/a/overview.md"
    files = {
        shared: _concept("notes:a.md"),
        "concepts/local_files/notes/a/overview.md": _concept("local_files:notes/a.md"),
        N42: _concept("p:42", [shared]),
    }
    m = plan_migration(files)
    _clean(m)
    assert m.rewrites == {}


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


# --- the command -----------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    identity = ("-c", "user.name=T", "-c", "user.email=t@example.com")
    return subprocess.run(
        ["git", *identity, *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _write(root: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _checkout(root: Path, files: dict[str, bytes]) -> Path:
    root.mkdir(exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "bundle")
    return root


def _read(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def _migrate(path: Path) -> int:
    return main(["migrate-paths", "--bundle", str(path)])


BUNDLE = {
    **_old("p:7"),
    P42: _concept("p:42", [P7]),
    "concepts/42/a.png": b"\x89PNG",
    "README.md": b"# KB\n",
}


def test_the_command_moves_the_files_and_commits_nothing(tmp_path, capsys):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    head = _git(repo, "rev-parse", "HEAD")
    assert _migrate(repo) == 0
    assert _read(repo) == {
        N7: _concept("p:7"),
        N42: _concept("p:42", [N7]),
        "concepts/p/42/a.png": b"\x89PNG",
        "README.md": b"# KB\n",
    }
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "diff", "--cached", "--name-only") == ""
    assert sorted(p.name for p in (repo / "concepts").iterdir()) == ["p"]
    out = capsys.readouterr().out
    assert "Moved 2 concepts and 1 other file; retargeted 2 links." in out
    assert "git reset --hard && git clean -fd" in out
    assert "git add -A && git diff --cached -M -l0" in out
    assert "commit this and open a request; kbforge does neither" in out


def test_the_bundle_defaults_to_the_current_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(_checkout(tmp_path / "kb", BUNDLE))
    assert main(["migrate-paths"]) == 0
    assert (tmp_path / "kb" / N42).exists()


def test_git_sees_every_concept_as_a_rename(tmp_path):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    _migrate(repo)
    _git(repo, "add", "-A")
    status = _git(repo, "diff", "--cached", "-M", "-l0", "--name-status")
    assert {line[0] for line in status.splitlines()} == {"R"}


def test_the_printed_undo_restores_the_checkout(tmp_path):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    _migrate(repo)
    _git(repo, "reset", "--hard")
    _git(repo, "clean", "-fd")
    assert _read(repo) == BUNDLE


def test_a_bundle_below_the_repository_root(tmp_path):
    files = {f"knowledge/{p}": c for p, c in BUNDLE.items()}
    outside = {"concepts/x/overview.md": _concept("p:x"), "README.md": b"top\n"}
    repo = _checkout(tmp_path / "kb", {**files, **outside})
    assert _migrate(repo / "knowledge") == 0
    after = _read(repo)
    assert f"knowledge/{N42}" in after and f"knowledge/{P42}" not in after
    assert {p: after[p] for p in outside} == outside


def test_a_chain_of_moves_overwrites_nothing(tmp_path):
    shared = "concepts/notes/a/overview.md"
    files = {
        shared: _concept("local_files:notes/a.md"),
        "concepts/a/overview.md": _concept("notes:a.md"),
    }
    repo = _checkout(tmp_path / "kb", files)
    assert _migrate(repo) == 0
    assert _read(repo) == {
        "concepts/local_files/notes/a/overview.md": files[shared],
        shared: files["concepts/a/overview.md"],
    }


def test_nothing_to_move(tmp_path, capsys):
    repo = _checkout(tmp_path / "kb", {N42: _concept("p:42")})
    assert _migrate(repo) == 0
    assert capsys.readouterr().out == "nothing to move\n"


def test_leftovers_exit_2_after_moving_the_rest(tmp_path, capsys):
    hand = {"concepts/hand/overview.md": b"---\ntitle: Mine\n---\n"}
    repo = _checkout(tmp_path / "kb", {**BUNDLE, **hand})
    assert _migrate(repo) == 2
    assert N42 in _read(repo)
    out = capsys.readouterr().out
    assert "1 file left for you to move or delete:\n" in out
    assert "  concepts/hand/overview.md: no kbforge id in its frontmatter\n" in out


def test_mentions_are_listed(tmp_path, capsys):
    repo = _checkout(tmp_path / "kb", {**BUNDLE, "README.md": f"{P7}\n".encode()})
    assert _migrate(repo) == 0
    out = capsys.readouterr().out
    assert "1 other reference to check by hand:\n  README.md:1: " in out


def _not_a_repo(root):
    _write(root, BUNDLE)


def _modified(root):
    (_checkout(root, BUNDLE) / "README.md").write_text("changed")


def _untracked(root):
    (_checkout(root, BUNDLE) / "concepts" / "new.txt").write_text("x")


def _missing(root):
    pass


def _taken(root):
    _checkout(root, {**BUNDLE, N42: _concept("other:thing")})


def _into_an_ignored_folder(root):
    _checkout(root, {**BUNDLE, ".gitignore": b"p/\n"})


def _no_concepts(root):
    _checkout(root, {"knowledge/" + P42: _concept("p:42")})


def _through_a_symlink(root):
    _checkout(root, BUNDLE)
    (root.parent / "elsewhere").mkdir()
    (root / "concepts" / "p").symlink_to(root.parent / "elsewhere")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "link")


def _through_an_ignored_symlink(root):
    _checkout(root, {**BUNDLE, ".gitignore": b"/concepts/p\n"})
    (root.parent / "elsewhere").mkdir()
    (root / "concepts" / "p").symlink_to(root.parent / "elsewhere")


def _not_checked_out(root):
    _checkout(root, BUNDLE)
    _git(root, "update-index", "--skip-worktree", P7)
    (root / P7).unlink()


def _taken_by_an_ignored_file(root):
    _checkout(root, {**BUNDLE, ".gitignore": b"concepts/p/\n"})
    _write(root, {N42: b"mine, and not in git"})


@pytest.mark.parametrize(
    "prepare, why",
    [
        (_not_a_repo, "is not in a git checkout"),
        (_modified, "has uncommitted changes"),
        (_untracked, "has uncommitted changes"),
        (_missing, "is not a folder"),
        (_taken, "another file is there and is not moving"),
        (_taken_by_an_ignored_file, "a file git does not track is there"),
        (_into_an_ignored_folder, f"git ignores {N42}"),
        (_no_concepts, "has no concepts/ folder"),
        (_through_a_symlink, "concepts/p is a file, not a folder"),
        (_through_an_ignored_symlink, "concepts/p is not a plain folder"),
        (_not_checked_out, f"{P7} is in git but not in this checkout"),
    ],
)
def test_a_refusal_writes_nothing(tmp_path, capsys, prepare, why):
    root = tmp_path / "kb"
    prepare(root)
    before = _read(root)
    assert _migrate(root) == 1
    assert _read(root) == before
    out = capsys.readouterr().out
    assert out.startswith("Refused, nothing was changed:\n") and why in out


def test_an_ignored_file_does_not_stop_the_move_and_stays(tmp_path):
    repo = _checkout(tmp_path / "kb", {**BUNDLE, ".gitignore": b".DS_Store\n"})
    (repo / "concepts" / "42" / ".DS_Store").write_bytes(b"x")
    assert _migrate(repo) == 0
    after = _read(repo)
    assert N42 in after and "concepts/42/.DS_Store" in after


def test_a_symlink_is_left_and_listed(tmp_path, capsys):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    (repo / "concepts" / "42" / "link.md").symlink_to("overview.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "link")
    assert _migrate(repo) == 2
    assert "concepts/42/link.md: not a regular file" in capsys.readouterr().out
    assert (repo / "concepts" / "42" / "link.md").is_symlink()


def test_a_non_ascii_path_moves(tmp_path):
    old, new = legacy_concept_path("p:größe"), concept_path("p:größe")
    repo = _checkout(tmp_path / "kb", {old: _concept("p:größe")})
    assert _migrate(repo) == 0
    assert (repo / new).exists() and not (repo / old).exists()


def test_a_failure_partway_says_how_to_restore(tmp_path, monkeypatch, capsys):
    repo = _checkout(tmp_path / "kb", BUNDLE)

    def full(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", full)
    assert _migrate(repo) == 1
    monkeypatch.undo()
    out = capsys.readouterr().out
    assert "Stopped partway: disk full" in out
    assert "git reset --hard && git clean -fd" in out
    _git(repo, "reset", "--hard")
    _git(repo, "clean", "-fd")
    assert _read(repo) == BUNDLE


def test_a_git_that_cannot_say_what_it_ignores_is_a_refusal(
    tmp_path, monkeypatch, capsys
):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    real = migrate._git

    def broken(bundle, *args, stdin=None):
        result = real(bundle, *args, stdin=stdin)
        if args[0] == "check-ignore":
            result.returncode, result.stderr = 128, b"fatal: no"
        return result

    monkeypatch.setattr(migrate, "_git", broken)
    assert _migrate(repo) == 1
    assert "could not ask git what it ignores: fatal: no" in capsys.readouterr().out
    assert _read(repo) == BUNDLE


def test_an_interrupt_partway_says_how_to_restore(tmp_path, monkeypatch, capsys):
    repo = _checkout(tmp_path / "kb", BUNDLE)

    def interrupted(self, data):
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "write_bytes", interrupted)
    assert _migrate(repo) == 1
    out = capsys.readouterr().out
    assert "Stopped partway: interrupted" in out
    assert "git reset --hard && git clean -fd" in out


# --- a file system that ignores case (macOS, Windows) ----------------------


@pytest.fixture
def ignores_case(tmp_path):
    (tmp_path / "probe").touch()
    if not (tmp_path / "PROBE").exists():
        pytest.skip("this file system tells case apart")


def _committed(repo: Path) -> set[str]:
    _git(repo, "add", "-A")
    return set(_git(repo, "ls-files").splitlines())


@pytest.mark.usefixtures("ignores_case")
def test_an_old_folder_named_like_the_system_does_not_swallow_it(tmp_path):
    files = {
        "concepts/Handbook/overview.md": _concept("handbook:Handbook.md"),
        "concepts/leave/overview.md": _concept("handbook:leave.md"),
    }
    repo = _checkout(tmp_path / "kb", files)
    assert _migrate(repo) == 0
    assert _committed(repo) == {
        "concepts/handbook/Handbook/overview.md",
        "concepts/handbook/leave/overview.md",
    }
    _git(repo, "reset", "--hard")
    _git(repo, "clean", "-fd")
    assert _read(repo) == files


@pytest.mark.usefixtures("ignores_case")
@pytest.mark.parametrize("stays", [".DS_Store", "empty/"])
def test_a_folder_that_stays_under_another_case_is_a_refusal(tmp_path, capsys, stays):
    files = {
        "concepts/Handbook/overview.md": _concept("handbook:Handbook.md"),
        ".gitignore": b".DS_Store\n",
    }
    repo = _checkout(tmp_path / "kb", files)
    left = repo / "concepts" / "Handbook" / stays
    left.mkdir() if stays.endswith("/") else left.write_bytes(b"x")
    before = _read(repo)
    assert _migrate(repo) == 1
    assert _read(repo) == before
    assert (
        "concepts/handbook and concepts/Handbook are one folder on this file system"
        in capsys.readouterr().out
    )


@pytest.mark.usefixtures("ignores_case")
def test_two_systems_differing_by_case_are_a_refusal(tmp_path, capsys):
    repo = _checkout(tmp_path / "kb", _old("Kb:one", "kb:two"))
    assert _migrate(repo) == 1
    assert "are one folder on this file system" in capsys.readouterr().out


def test_a_move_that_did_not_land_where_planned_is_reported(
    tmp_path, monkeypatch, capsys
):
    repo = _checkout(tmp_path / "kb", BUNDLE)
    real = os.replace

    def misplaced(src, dst):
        real(src, str(dst).replace("/p/7/", "/p/42/x"))

    monkeypatch.setattr(os, "replace", misplaced)
    assert _migrate(repo) == 1
    assert f"Stopped partway: {N7} is not where it was put" in capsys.readouterr().out
