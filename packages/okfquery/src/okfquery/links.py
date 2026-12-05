"""OKF §6: what a link or a path field points at, and the links in a body.

Pure, like `parse`: text in, strings out. Two jobs.

`body_links` finds the links OKF §6.1 counts -- `[text](target)` and
reference-style links, nothing else. A CommonMark parser does it, not a regex:
code spans, fenced and indented code, escapes, nested brackets and reference
definitions are where a pattern match finds links that are not there, or misses
ones that are. Images embed an asset and autolinks are bare URLs; neither is a
link in OKF's sense.

`resolve` is the one resolution rule (§6) for both links and path fields: a URI
scheme is external, a leading `/` is the bundle root, anything else is the
directory of the file that holds it. Both in-bundle forms are valid and a
consumer MUST resolve both (§11.2).
"""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote

from markdown_it import MarkdownIt

# CommonMark plus GFM tables (OKF §4.2): links inside a table cell are links.
_MD = MarkdownIt("commonmark").enable("table")

# RFC 3986 §3.1: ALPHA *( ALPHA / DIGIT / "+" / "-" / "." ) ":". An underscore
# is not allowed, so kbforge's `local_files:apps/x.md` source id is a relative
# path by this rule -- which is fine: it resolves to no concept, so it is no edge.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")

# A GFM footnote definition (`[^id]: text`, OKF §4.2 and §5.1) would otherwise
# parse as a link reference definition when its text looks like a destination,
# turning every `[^id]` citation into a link to it. Drop the marker; the text
# stays, and so does any real link inside it.
_FOOTNOTE_DEF = re.compile(r"^( {0,3})\[\^[^\]\s]+\]:", re.MULTILINE)


def body_links(body: str) -> list[str]:
    """Every link target in `body`, in document order, as written after
    CommonMark's own normalization (so a space arrives as `%20`)."""
    targets: list[str] = []
    for token in _MD.parse(_FOOTNOTE_DEF.sub(r"\1", body)):
        for child in token.children or ():
            if child.type == "link_open" and child.markup != "autolink":
                href = child.attrGet("href")
                if isinstance(href, str) and href:
                    targets.append(href)
    return targets


def is_external(value: str) -> bool:
    """A URI with a scheme, or a network path (`//host/...`)."""
    return bool(_SCHEME.match(value)) or value.startswith("//")


def resolve(source: str, value: str) -> str | None:
    """`value`, written in the file at bundle path `source`, as a bundle path
    (no leading `/`, no fragment, percent-decoded), or None when it points
    outside the bundle: a URI, a network path, or a `..` past the root.

    A value that is only a fragment (`#usage`) names a place in `source`
    itself; it is returned as `source`, and callers that want links *between*
    concepts drop it."""
    value = value.strip()
    if not value or is_external(value):
        return None
    path = unquote(value.split("#", 1)[0].split("?", 1)[0])
    if not path:
        return source
    base = "" if path.startswith("/") else posixpath.dirname(source)
    joined = posixpath.normpath(posixpath.join(base, path.lstrip("/")))
    if joined == ".." or joined.startswith("../"):
        return None
    return "" if joined == "." else joined
