"""Bundle on disk -> a DuckDB connection with the schema filled.

Ephemeral by design: nothing is cached and nothing is written, so the tables
cannot disagree with the files they came from. That is also why no query index is
committed into a bundle -- an index derived from `ProposedChange.concepts` would
be a THIRD carrier of the same concept, and kbforge already has two. The OKF
root `index.md` that `okfquery index` writes is not that: it is navigation,
rebuilt from the merged files, and `--check` fails CI when it drifts."""

from __future__ import annotations

import json
import os
import posixpath
from pathlib import Path

import duckdb

from okfquery.links import is_external, resolve
from okfquery.parse import Concept, Problem, is_reserved, load_mapping, parse, split
from okfquery.schema import SCHEMA_SQL

ROOT_INDEX = "index.md"


class EmptyMirrorError(Exception):
    """A --mirror path holding no document slots. Raised rather than passed
    through, because read_json_auto's own error on a zero-match glob names a
    pattern, not the directory the user typed."""


def _read(file: Path) -> str:
    # errors="replace", not the bare default: a mis-encoded file is exactly the
    # pathology this tool exists to surface. Raising here would abort the whole
    # load over one file; U+FFFD replacement characters let it through to
    # `parse()`, which reports what it can.
    return file.read_text("utf-8", errors="replace")


def scan(bundle: Path) -> list[Path]:
    """Every `.md` file that is part of the bundle, sorted (§3.2).

    The whole bundle root, not one kbforge directory: OKF puts concepts wherever
    the producer organizes them. Names starting with `.` are not part of the
    bundle (rule 4), and nothing outside the root is read (rule 5): symlinked
    directories are not descended, and a symlinked file is kept only when it
    resolves inside the root. Whether a file is a concept is `parse`'s call."""
    root = bundle.resolve()
    found: list[Path] = []
    for directory, dirs, files in os.walk(bundle):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in files:
            if name.startswith(".") or not name.endswith(".md"):
                continue
            file = Path(directory) / name
            # A dangling link is not a file; one that leaves the root is not ours.
            if not file.is_file() or (
                file.is_symlink() and not file.resolve().is_relative_to(root)
            ):
                continue
            found.append(file)
    return sorted(found)


def _reserved_problems(path: str, content: str) -> tuple[dict, list[Problem]]:
    """A reserved file's §8/§9 conformance, and the root index's bundle metadata
    (§8.1). Neither file is ever a concept (§3.1), whatever it holds."""
    raw, _, problem = split(content)
    if problem is not None:
        return {}, [problem]
    if raw is None:
        return {}, []
    if path != ROOT_INDEX:
        where = (
            "§9: log.md"
            if path.endswith("log.md")
            else "§8: an index.md below the root"
        )
        return {}, [Problem("reserved-frontmatter", f"{where} has no frontmatter")]
    front, problem = load_mapping(raw)
    return (front or {}), ([problem] if problem else [])


def _v02_or_earlier(okf_version: object) -> bool:
    """§12.1: a bundle that declares 0.2 or earlier, or no version at all."""
    if okf_version is None or okf_version == "":
        return True
    try:
        major, minor = (int(p) for p in str(okf_version).split(".")[:2])
    except ValueError:
        return False
    return (major, minor) <= (0, 2)


def _kbforge_link(target: str) -> str | None:
    """kbforge's `links` key: a bundle path from the root, written raw. Not a
    URI reference -- kbforge percent-encodes only in the `## Related` body
    section -- so a `#`, `?` or `%` is part of the path, never cut or decoded."""
    joined = posixpath.normpath(target.removeprefix("./").lstrip("/"))
    return None if joined == ".." or joined.startswith("../") else joined


def _link_rows(
    path: str, concept: Concept, concepts: set[str], fallback: bool
) -> set[tuple[str, str, str | None, str]]:
    """(path, target, resolved, via) for one concept.

    Every body link is a row, external or not, broken or not (§6.1: a broken
    link is not malformed). A path field is a row only when it resolves to a
    concept -- that is when it is a graph edge (§6.4); otherwise it is a URL or
    a scope descriptor, and the `sources` table already holds it. kbforge's
    `links` key names bundle paths without a leading `/`, so it is read from the
    root, as kbforge writes it."""
    rows: set[tuple[str, str, str | None, str]] = set()
    for target in concept.body_links:
        if not target.startswith("#"):  # a place in this file, not a link
            rows.add((path, target, resolve(path, target), "body"))
    for target in concept.links:
        rows.add((path, target, _kbforge_link(target), "links"))
    for via, value in concept.path_fields:
        resolved = resolve(path, value)
        if resolved not in concepts and fallback and not value.startswith("/"):
            # §6.2: a v0.2 bundle wrote bare path fields from the root.
            resolved = None if is_external(value) else resolve(path, "/" + value)
        if resolved in concepts:
            rows.add((path, value, resolved, via))
    return rows


def _mirror_view(con: duckdb.DuckDBPyConnection, mirror: Path) -> None:
    # Shallow, never `**/*.json`: grounding.SIDECAR_DIR keeps flat
    # {doc_id: content_hash} maps in <mirror>/_grounding/, and unioning those
    # into a CanonicalDocument view would wreck read_json_auto's inferred schema.
    slots = sorted(mirror.glob("*.json"))
    if not slots:
        raise EmptyMirrorError(
            f"mirror {mirror} holds no document slots (*.json); "
            "nothing to attach as the `mirror` view"
        )
    pattern = str(mirror / "*.json").replace("'", "''")
    con.execute(f"CREATE VIEW mirror AS SELECT * FROM read_json_auto('{pattern}')")


def load(
    bundle: Path,
    mirror: Path | None = None,
    *,
    database: str = ":memory:",
) -> duckdb.DuckDBPyConnection:
    """An OKF bundle as a DuckDB connection.

    Returns the connection itself, unwrapped. An OKF bundle is just a DuckDB
    database: COPY ... TO 'x.parquet', ATTACH, joining against your own CSV, and
    INSTALL fts over `body` all work because the real object comes back.

    `database` exists for `okfquery shell`, which needs the same tables in a file
    the duckdb CLI can open. Everything else takes the default.
    """
    bundle = Path(bundle)
    con = duckdb.connect(database)
    # Set before anything is inserted: TIMESTAMPTZ values render in the session
    # timezone, and a bundle should read the same on every machine.
    con.execute("SET timezone = 'UTC'")
    con.execute(SCHEMA_SQL)

    concepts: list[tuple] = []
    sources: list[tuple] = []
    problems: list[tuple] = []
    parsed: dict[str, Concept] = {}
    meta: dict = {}

    for file in scan(bundle):
        path = file.relative_to(bundle).as_posix()
        content = _read(file)
        if is_reserved(file.name):
            found, issues = _reserved_problems(path, content)
            meta = found if path == ROOT_INDEX else meta
            problems.extend((path, p.kind, p.detail, p.severity) for p in issues)
            continue
        concept = parse(content)
        problems.extend((path, p.kind, p.detail, p.severity) for p in concept.problems)
        if not concept.is_concept:
            continue
        parsed[path] = concept
        concepts.append(
            (
                path,
                concept.type,
                concept.title,
                concept.description,
                concept.generated_by,
                concept.generated_at,
                json.dumps(concept.facets) if concept.facets else None,
                concept.body,
            )
        )
        for ordinal, source in concept.sources:
            sources.append(
                (
                    path,
                    ordinal,
                    source["id"],
                    source["resource"],
                    source["content_hash"],
                )
            )

    fallback = _v02_or_earlier(meta.get("okf_version"))
    links = sorted(
        (
            row
            for path, concept in parsed.items()
            for row in _link_rows(path, concept, set(parsed), fallback)
        ),
        key=lambda r: (r[0], r[3], r[1]),
    )

    if concepts:
        con.executemany(
            "INSERT INTO concepts VALUES (?, ?, ?, ?, ?, ?, ?, ?)", concepts
        )
    if sources:
        con.executemany("INSERT INTO sources VALUES (?, ?, ?, ?, ?)", sources)
    if links:
        con.executemany("INSERT INTO links VALUES (?, ?, ?, ?)", links)
    if problems:
        con.executemany("INSERT INTO problems VALUES (?, ?, ?, ?)", problems)

    if mirror is not None:
        _mirror_view(con, Path(mirror))
    return con
