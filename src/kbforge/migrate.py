"""`kbforge migrate-paths`: move a published bundle from the pre-0.18.0 paths to
the ones with the system in them (architecture.md §5.4).

Works on files alone, with no state, no project and no forge, because each
concept says whose it is: its first source is the document it was built from.
A file moves only when its path is exactly the one kbforge would have given that
document, so nothing here guesses.

Two things change inside a file, both of them kbforge's own: the entries of
`links`, and the targets of the `## Related` section. The rest is kept byte for
byte, since a reviewer should see renames, not reformatting."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote

import yaml

from kbforge.layout import legacy_concept_path
from kbforge.related import _LINE, MARKER, _target
from kbforge.synthesize import concept_path

_FRONT = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
# A lookahead, so every `concepts/` on a line starts a candidate of its own.
_CONCEPT_REF = re.compile(r"(?=(concepts/.*?/overview\.md))")
_INLINE = re.compile(r"\]\(\s*([^)\s]+)")
_REFERENCE = re.compile(r"^ {0,3}\[[^\]]+\]:\s*(\S+)")
_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class Migration:
    """What `migrate-paths` would do. Paths are bundle-relative."""

    moves: dict[str, str] = field(default_factory=dict)
    """Every file that moves, old path to new."""
    rewrites: dict[str, bytes] = field(default_factory=dict)
    """New content by new path, only where it changed."""
    concepts: int = 0
    links: int = 0
    leftovers: list[str] = field(default_factory=list)
    """Concept files that need a person."""
    mentions: list[str] = field(default_factory=list)
    """What still points at an old path, or no longer resolves. Never edited."""
    problems: list[str] = field(default_factory=list)
    """Non-empty means nothing may be written."""


def owner_id(front: dict) -> str | None:
    """The doc_id a concept was built from: its first source (0.5.0 and later),
    else the first entry of the `resource` list earlier versions wrote."""
    sources = front.get("sources")
    if isinstance(sources, list) and sources and isinstance(sources[0], dict):
        found = sources[0].get("id")
        return found if isinstance(found, str) else None
    resource = front.get("resource")
    if isinstance(resource, list) and resource and isinstance(resource[0], dict):
        system, native = resource[0].get("system"), resource[0].get("native_id")
        if isinstance(system, str) and native is not None:
            return f"{system}:{native}"
    return None


def _text(content: bytes) -> str | None:
    if b"\x00" in content:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _front(text: str) -> dict:
    match = _FRONT.match(text)
    if match is None:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _rewrite_links(front: str, moved: Mapping[str, str]) -> tuple[str, int]:
    """Replace each moved entry of `links` where it stands. Re-dumping the
    frontmatter would drop comments and reflow what a person wrote."""
    root = yaml.compose(front, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        return front, 0
    entries: dict[int, yaml.ScalarNode] = {}
    for key, value in root.value:
        if key.value == "links" and isinstance(value, yaml.SequenceNode):
            # By position: an alias composes to the node it points at.
            entries |= {
                n.start_mark.index: n
                for n in value.value
                if isinstance(n, yaml.ScalarNode)
            }
    count = 0
    for start in sorted(entries, reverse=True):  # last first: offsets stay true
        node = entries[start]
        end = node.end_mark
        assert end is not None  # always set by `compose`
        new = moved.get(posixpath.normpath(node.value))
        if new is None:
            continue
        dumped = yaml.safe_dump([new], allow_unicode=True, width=float("inf"))
        front = front[:start] + dumped[2:].rstrip("\n") + front[end.index :]
        count += 1
    return front, count


def _rewrite_section(body: str, moved: Mapping[str, str]) -> tuple[str, int]:
    """Retarget the bullets after the last marker line, which is the section
    kbforge rendered; an earlier marker is part of someone's text."""
    lines = body.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.strip() == MARKER]
    count = 0
    for i in range(starts[-1] + 1 if starts else len(lines), len(lines)):
        match = _LINE.match(lines[i])
        new = match and moved.get(posixpath.normpath(unquote(match.group(1))))
        if match and new:
            head, tail = lines[i][: match.start(1)], lines[i][match.end(1) :]
            lines[i] = head + _target(new) + tail
            count += 1
    return "".join(lines), count


def _rewrite(text: str, moved: Mapping[str, str]) -> tuple[str, int] | None:
    """The concept with its links retargeted, or None if that cannot be done
    without changing another key (an entry that is an alias, say)."""
    match = _FRONT.match(text)
    if match is None:
        return text, 0
    front, in_front = _rewrite_links(match.group(1), moved)
    body, in_body = _rewrite_section(text[match.end(1) :], moved)
    before, after = _front(text), _front(text[: match.start(1)] + front + "\n---\n")
    old = before.pop("links", None)
    if in_front and (
        not isinstance(old, list)
        or after.pop("links", None)
        != [
            moved.get(posixpath.normpath(x), x) if isinstance(x, str) else x
            for x in old
        ]
        or before != after
    ):
        return None
    return text[: match.start(1)] + front + body, in_front + in_body


def _above(path: str, folders: Mapping[str, str]) -> str | None:
    """The nearest folder above `path` that holds a concept."""
    folder = posixpath.dirname(path)
    while folder:
        if folder in folders:
            return folder
        folder = posixpath.dirname(folder)
    return None


def _blocked(moves: Mapping[str, str], files: Mapping[str, bytes]) -> list[str]:
    staying = files.keys() - moves.keys()
    problems = []
    for old, new in moves.items():
        if new in staying:
            problems.append(
                f"{old} cannot move to {new}: another file is there and is not moving"
            )
        folder = posixpath.dirname(new)
        while folder:
            if folder in staying:
                problems.append(
                    f"{old} cannot move to {new}: {folder} is a file, not a folder"
                )
            folder = posixpath.dirname(folder)
    return problems


def plan_migration(files: Mapping[str, bytes]) -> Migration:
    """What moves, from every file of the bundle. Pure: writes nothing."""
    moved: dict[str, str] = {}  # a concept's old path to where links should point
    moves: dict[str, str] = {}
    current: set[str] = set()  # new paths, which no mention is wrong to name
    rewritable: list[str] = []
    folders: dict[str, str] = {}  # every concept's folder to its folder afterwards
    leftovers: list[str] = []

    owners = {
        path: owner_id(_front(_text(files[path]) or ""))
        for path in sorted(files)
        if path.startswith("concepts/") and posixpath.basename(path) == "overview.md"
    }
    for path, doc_id in owners.items():
        folders[posixpath.dirname(path)] = posixpath.dirname(path)
        if doc_id is None:
            leftovers.append(f"{path}: no kbforge id in its frontmatter")
            continue
        old = posixpath.normpath(legacy_concept_path(doc_id))
        new = posixpath.normpath(concept_path(doc_id))
        if path == new:
            current.add(new)
            rewritable.append(path)
        elif path != old:
            leftovers.append(f"{path}: holds {doc_id}, which belongs at {new}")
        elif owners.get(new) == doc_id:
            moved[path] = concept_path(doc_id)
            leftovers.append(f"{path}: {new} exists too; delete one of them")
        else:
            moved[path] = concept_path(doc_id)
            moves[path] = new
            current.add(new)
            rewritable.append(path)
            folders[posixpath.dirname(path)] = posixpath.dirname(new)
    concepts = len(moves)

    for path in sorted(files):
        if path in owners:
            continue
        folder = _above(path, folders)
        if folder is not None and folders[folder] != folder:
            moves[path] = folders[folder] + path[len(folder) :]

    problems = _blocked(moves, files)
    rewrites: dict[str, bytes] = {}
    links = 0
    for path in rewritable:
        text = _text(files[path]) or ""
        result = _rewrite(text, moved)
        if result is None:
            problems.append(
                f"{path}: its links could not be rewritten without changing other keys"
            )
            continue
        links += result[1]
        if result[1]:
            rewrites[moves.get(path, path)] = result[0].encode("utf-8")

    return Migration(
        moves=moves,
        rewrites=rewrites,
        concepts=concepts,
        links=links,
        leftovers=leftovers,
        mentions=_mentions(files, moves, rewrites, moved, current),
        problems=problems,
    )


def _mentions(
    files: Mapping[str, bytes],
    moves: Mapping[str, str],
    rewrites: Mapping[str, bytes],
    moved: Mapping[str, str],
    current: set[str],
) -> list[str]:
    old_tree, new_tree = _tree(files), _tree(moves.get(p, p) for p in files)
    others = [p for p in moves if p not in moved]  # images and the like: few
    came_from = {new: old for old, new in moves.items()}
    found: list[str] = []
    for path, content in sorted((moves.get(p, p), c) for p, c in files.items()):
        text = _text(rewrites.get(path, content))
        if text is None:
            continue
        was = came_from.get(path, path)
        # A path one concept left can be the one another moved to. On a line
        # this command wrote, it means the newcomer; anywhere else, whoever
        # used to be there.
        original = set((_text(content) or "").splitlines()) if path in rewrites else ()
        for number, line in enumerate(text.splitlines(), 1):
            refs = {
                posixpath.normpath(form)
                for ref in _CONCEPT_REF.findall(line)
                for form in (ref, unquote(ref))
            }
            written = path in rewrites and line not in original
            stale = refs & moved.keys() - (current if written else set())
            if stale or ("concepts/" in line and any(o in line for o in others)):
                if path == "index.md":
                    found.append("index.md: run `okfquery index` again")
                    break
                found.append(f"{path}:{number}: {line.strip()[:160]}")
            elif path.endswith(".md"):
                found += [
                    f"{path}:{number}: relative link {target} no longer resolves"
                    for target in _broken(line, was, path, moves, old_tree, new_tree)
                ]
    return found


def _tree(paths) -> set[str]:
    """The files and every folder above them."""
    tree: set[str] = set()
    for path in paths:
        while path and path not in tree:
            tree.add(path)
            path = posixpath.dirname(path)
    return tree


def _broken(
    line: str,
    was: str,
    now: str,
    moves: Mapping[str, str],
    old_tree: set[str],
    new_tree: set[str],
) -> list[str]:
    """Relative links on `line` that resolved before the move and do not reach
    the same file after it."""
    targets = _INLINE.findall(line) + _REFERENCE.findall(line)
    broken = []
    for target in targets:
        if target.startswith(("/", "#")) or _SCHEME.match(target):
            continue
        bare = unquote(re.split(r"[?#]", target, maxsplit=1)[0])
        before = posixpath.normpath(posixpath.join(posixpath.dirname(was), bare))
        after = posixpath.normpath(posixpath.join(posixpath.dirname(now), bare))
        if before not in old_tree:
            continue
        expected = moves.get(before, before)
        if after not in new_tree or (before in moves and after != expected):
            broken.append(target)
    return broken
