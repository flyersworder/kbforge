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

import os
import posixpath
import re
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import unquote

import yaml

from kbforge.canonical import is_folder_name, is_git_name
from kbforge.layout import legacy_concept_path
from kbforge.related import _LINE, MARKER, link_target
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
        if isinstance(found, str) and found.partition(":")[2].strip():
            return found
        return None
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


def _front(text: str) -> dict | None:
    """The frontmatter, {} if there is none, None if it cannot be parsed. PyYAML
    raises its own errors, but also ValueError on a date like 2024-02-30."""
    match = _FRONT.match(text)
    if match is None:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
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
            lines[i] = head + link_target(new) + tail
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
    if before is None or after is None:
        return None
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


def _folders_above(path: str) -> list[str]:
    """Nearest first; of a relative path."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[:n]) for n in range(len(parts), 0, -1)]


def _blocked(moves: Mapping[str, str], files: Mapping[str, bytes]) -> list[str]:
    """Why these moves would lose or misplace a file. Every destination has to be
    under `concepts/`, free, and used once."""
    occupied = (files.keys() - moves.keys()) | set(moves.values())
    staying = files.keys() - moves.keys()
    first: dict[str, str] = {}
    problems = []
    for old, new in moves.items():
        why = None
        if posixpath.normpath(new) != new or not new.startswith("concepts/"):
            why = "that is outside concepts/"
        elif any(is_git_name(part) for part in new.split("/")):
            why = "git reserves that name"
        elif new in staying:
            why = "another file is there and is not moving"
        elif new in first:
            why = f"{first[new]} moves there too"
        else:
            above = [f for f in _folders_above(new) if f in occupied]
            if above:
                why = f"{above[0]} is a file, not a folder"
        first.setdefault(new, old)
        if why:
            problems.append(f"{old} cannot move to {new}: {why}")
    return problems


def plan_migration(files: Mapping[str, bytes]) -> Migration:
    """What moves, from every file of the bundle. Pure: writes nothing."""
    moved: dict[str, str] = {}  # a concept's old path to where links should point
    moves: dict[str, str] = {}
    current: set[str] = set()  # new paths, which no mention is wrong to name
    rewritable: list[str] = []
    folders: dict[str, str] = {}  # every concept's folder to its folder afterwards
    leftovers: list[str] = []

    fronts = {
        path: _front(_text(files[path]) or "")
        for path in sorted(files)
        if path.startswith("concepts/") and posixpath.basename(path) == "overview.md"
    }
    owners = {path: owner_id(front or {}) for path, front in fronts.items()}
    for path, doc_id in owners.items():
        folders[posixpath.dirname(path)] = posixpath.dirname(path)
        if fronts[path] is None:
            leftovers.append(f"{path}: its frontmatter could not be parsed")
            continue
        if doc_id is None:
            leftovers.append(f"{path}: no kbforge id in its frontmatter")
            continue
        # An id is file content: `../..:x` must not choose where a file goes.
        if not is_folder_name(doc_id.partition(":")[0]):
            leftovers.append(f"{path}: the system in its id cannot be a folder name")
            continue
        old = posixpath.normpath(legacy_concept_path(doc_id))
        new = posixpath.normpath(concept_path(doc_id))
        if path == new:
            current.add(new)
            rewritable.append(path)
            if old not in files:
                # Moved earlier, perhaps by hand, which left links to it behind.
                moved[old] = concept_path(doc_id)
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
        folder = next((f for f in _folders_above(path) if f in folders), None)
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
            stale = (refs & moved.keys()) - (current if written else set())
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


UNDO = "git reset --hard && git clean -fd"
REVIEW = "git add -A && git diff --cached -M -l0"


def _git(bundle: Path, *args: str, stdin: bytes | None = None):
    return subprocess.run(
        ["git", *args], cwd=bundle, input=stdin, capture_output=True, check=False
    )


def _unusable(bundle: Path) -> str | None:
    """Why this folder cannot be migrated safely, or None. The whole repository
    has to be clean, not just the bundle: that is what makes the undo exact."""
    if not bundle.is_dir():
        return f"{bundle} is not a folder"
    try:
        inside = _git(bundle, "rev-parse", "--is-inside-work-tree")
        # Explicit, because a user's config can hide untracked files.
        status = _git(bundle, "status", "--porcelain", "--untracked-files=normal")
    except OSError as exc:
        return f"could not run git: {exc}"
    if inside.returncode or inside.stdout.strip() != b"true" or status.returncode:
        why = os.fsdecode(inside.stderr or status.stderr).strip()
        return f"{bundle} is not in a git checkout" + (f" ({why})" if why else "")
    if status.stdout:
        return f"{bundle} has uncommitted changes; commit or stash them first"
    if not (bundle / "concepts").is_dir():
        return (
            f"{bundle} has no concepts/ folder; point --bundle at the folder that "
            "holds it"
        )
    return None


def _plan_checkout(bundle: Path) -> Migration:
    """`plan_migration` over the tracked files, plus what only the disk and git
    know: files git does not track, links, and ignore rules."""
    listed = _git(bundle, "ls-files", "-z").stdout.split(b"\0")
    tracked = [os.fsdecode(name) for name in listed if name]
    absent = [p for p in tracked if not os.path.lexists(bundle / p)]
    if absent:
        return Migration(
            problems=[f"{p} is in git but not in this checkout" for p in absent]
        )
    odd = {
        p for p in tracked if (bundle / p).is_symlink() or not (bundle / p).is_file()
    }
    plan = plan_migration(
        {p: b"" if p in odd else (bundle / p).read_bytes() for p in tracked}
    )
    stuck = sorted(odd & plan.moves.keys())
    moves = {old: new for old, new in plan.moves.items() if old not in odd}
    problems = plan.problems or _blocked_on_disk(bundle, moves)
    if not problems and moves:
        names = b"\0".join(os.fsencode(new) for new in moves.values())
        asked = _git(bundle, "check-ignore", "-z", "--stdin", stdin=names)
        if asked.returncode not in (0, 1):  # 1: nothing is ignored
            why = os.fsdecode(asked.stderr).strip()
            problems = [f"could not ask git what it ignores: {why}"]
        else:
            problems = [
                f"git ignores {os.fsdecode(name)}, so committing the move would lose it"
                for name in asked.stdout.split(b"\0")
                if name
            ]
    return replace(
        plan,
        moves=moves,
        problems=problems,
        leftovers=plan.leftovers + [f"{p}: not a regular file" for p in stuck],
    )


def _name_key(bundle: Path) -> Callable[[str], str]:
    """Maps a path to what this file system tells names apart by. macOS and
    Windows ignore case, and macOS also how accents are encoded."""
    probe = "CONCEPTS"
    if not os.path.lexists(bundle / probe) or probe in os.listdir(bundle):
        return lambda path: path
    return lambda path: unicodedata.normalize("NFC", path).casefold()


def _disk_files(bundle: Path) -> Iterator[str]:
    """What is really under `concepts/`, spelled as the disk spells it: files,
    links and empty folders."""
    for root, dirs, names in os.walk(bundle / "concepts"):
        here = Path(root).relative_to(bundle).as_posix()
        links = [d for d in dirs if (Path(root) / d).is_symlink()]
        yield from (f"{here}/{name}" for name in [*names, *links])
        if not dirs and not names:
            yield f"{here}/"


def _blocked_on_disk(bundle: Path, moves: Mapping[str, str]) -> list[str]:
    key = _name_key(bundle)
    moving = {key(old) for old in moves}
    # Every folder there will be afterwards, by key: two spellings of one key
    # would silently become one folder, under whichever name was there first.
    folders = {
        key(folder): folder
        for path in _disk_files(bundle)
        if key(path) not in moving
        for folder in _folders_above(path)
    }
    problems: set[str] = set()
    for old, new in moves.items():
        if key(new) not in moving and os.path.lexists(bundle / new):
            problems.add(
                f"{old} cannot move to {new}: a file git does not track is there"
            )
        for folder in _folders_above(new):
            here = bundle / folder
            # A link is refused too: writing through it can leave the bundle.
            if here.is_symlink() or (
                key(folder) not in moving and here.exists() and not here.is_dir()
            ):
                problems.add(
                    f"{old} cannot move to {new}: {folder} is not a plain folder"
                )
            elif (other := folders.setdefault(key(folder), folder)) != folder:
                problems.add(
                    f"{folder} and {other} are one folder on this file system; remove "
                    "what git does not track there, or run this on Linux"
                )
                break
    return sorted(problems)


def _remove_emptied(bundle: Path, moves: Iterable[str]) -> None:
    for old in moves:
        for folder in _folders_above(old):
            if folder == "concepts":
                break
            try:
                (bundle / folder).rmdir()
            except OSError:  # not empty, or already gone with an earlier file
                if (bundle / folder).exists():
                    break


def apply_migration(bundle: Path, m: Migration) -> None:
    """Carry out a plan without problems. Every file is set aside before any is
    put down, because one concept's old path can be another's new one. The
    emptied folders go in between: on a file system that ignores case, an old
    `Handbook/` would otherwise take in all of system `handbook`."""
    aside = Path(tempfile.mkdtemp(prefix=".kbforge-migrate-", dir=bundle))
    order = list(m.moves.items())
    for i, (old, _) in enumerate(order):
        os.replace(bundle / old, aside / str(i))
    _remove_emptied(bundle, m.moves)
    for i, (_, new) in enumerate(order):
        (bundle / new).parent.mkdir(parents=True, exist_ok=True)
        os.replace(aside / str(i), bundle / new)
    aside.rmdir()
    for path, content in m.rewrites.items():
        (bundle / path).write_bytes(content)
    if lost := set(m.moves.values()) - set(_disk_files(bundle)):
        raise OSError(f"{min(lost)} is not where it was put")


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def cmd_migrate_paths(bundle: Path) -> int:
    """0 done or nothing to do, 1 refused or failed, 2 done but some files need
    a person."""
    why = _unusable(bundle)
    m = Migration(problems=[why]) if why else _plan_checkout(bundle)
    if m.problems:
        print("Refused, nothing was changed:")
        print(*(f"  {p}" for p in m.problems), sep="\n")
        return 1

    changed = bool(m.moves or m.rewrites)
    if changed:
        try:
            apply_migration(bundle, m)
        except (OSError, KeyboardInterrupt) as exc:
            print(f"Stopped partway: {str(exc) or 'interrupted'}")
            print(f"Restore the bundle folder by running in it: {UNDO}")
            return 1
        others = len(m.moves) - m.concepts
        print(
            f"Moved {_count(m.concepts, 'concept')} and "
            f"{_count(others, 'other file')}; retargeted {_count(m.links, 'link')}."
        )
    else:
        print("nothing to move")
    if m.leftovers:
        print(f"\n{_count(len(m.leftovers), 'file')} left for you to move or delete:")
        print(*(f"  {line}" for line in m.leftovers), sep="\n")
        print("Then commit, and run this again to update the links to them.")
    if m.mentions:
        print(f"\n{_count(len(m.mentions), 'other reference')} to check by hand:")
        print(*(f"  {line}" for line in m.mentions), sep="\n")
    if changed:
        print(f"\nIn the bundle folder, to review: {REVIEW}")
        print(f"To undo: {UNDO}")
        print("Then commit this and open a request; kbforge does neither.")
    return 2 if m.leftovers else 0
