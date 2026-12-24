"""Per-claim citations as OKF footnotes (§5.1, architecture.md §7.6).

A footnote's label is the `id` of the `sources` entry it cites. The model writes
short markers (`[^2]`), kbforge turns them into labels and writes every
definition, and `validate` binds both to `sources`: a synthesizer can say which
document supports a claim, but never invent one."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import unquote

from kbforge.models import ProposedChange
from kbforge.related import link_target, link_text
from kbforge.synthesize import concept_path, label

if TYPE_CHECKING:
    from markdown_it import MarkdownIt
    from markdown_it.token import Token

_REF = re.compile(r"\[\^([^\]\n]*)\]")
_NUMBERED = re.compile(r"\[\^(\d+)\]")
_DEFINITION = re.compile(
    r"^[ \t]*(?:(?:>|[-*+]|\d{1,9}[.)]|\[[ xX]\])[ \t]*)*\[\^[^\]\n]*\]:.*$",
    re.MULTILINE,
)
"""Any line that could render as a definition, inside a quote, a list item or
code too. The first definition of a label wins, so one kbforge did not write
would replace its link."""
_TRAILING = re.compile(r" {0,3}\[\^[^\]]*\]:")
_NEWLINES = re.compile("\r\n?|[\v\f\x1c\x1d\x1e\x85\u2028\u2029]")
_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_LISTED = (
    *("bullet_list_open", "ordered_list_open", "blockquote_open"),
    *("table_open", "fence", "code_block"),
)
_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t:|-]*)?$", re.MULTILINE)
_URL_MARKER = re.compile(r"((?:https?://|ftp://|www\.)\S*?)(?=\[\^\d)", re.IGNORECASE)


@cache
def parser() -> MarkdownIt:
    """Needs the `llm` extra, as everything that checks a model's body does."""
    from markdown_it import MarkdownIt
    from mdit_py_plugins.footnote import footnote_plugin

    md = MarkdownIt("commonmark").enable("table")
    return md.use(
        footnote_plugin, inline=False, move_to_end=False, always_match_refs=True
    )


def strip_definitions(body: str) -> str:
    """Drop the definitions a model wrote at the end: kbforge writes them. One
    anywhere else may be a claim, and `check_markers` asks for it again."""
    lines = _NEWLINES.sub("\n", body).split("\n")
    while lines and (not lines[-1].strip() or _TRAILING.match(lines[-1])):
        lines.pop()
    return "\n".join(lines).strip("\n").rstrip()


def plain_notes(text: str, whole: str = "") -> str:
    """A source's own footnotes as words. The writer cites with the same syntax,
    so a sentence copied with its `[^2]` would cite our document 2. A label that is
    neither a number nor defined, here or in the `whole` document an extract is
    from, is left alone: `[^a-z]` is a pattern."""
    defined = {m[1] for m in re.finditer(r"\[\^([^\]\n]*)\]:", f"{text}\n{whole}")}
    return _REF.sub(
        lambda m: f"(note {m[1]})" if m[1].isdigit() or m[1] in defined else m[0], text
    )


def _cites(*tokens: Token) -> bool:
    return any(c.type == "footnote_ref" for t in tokens for c in t.children or [])


def _claims(tokens: list[Token]) -> list[tuple[str, bool]]:
    """Every paragraph, list item text and table, and whether it cites. A line
    ending in a colon that introduces a list, quote, table or code is not a claim.
    A paragraph with `---` under it is a heading to a parser, and a claim here."""
    out: list[tuple[str, bool]] = []
    table: list[Token] | None = None
    for i, token in enumerate(tokens):
        if token.type == "table_open":
            table = []
        elif token.type == "table_close" and table is not None:
            out.append((" | ".join(t.content for t in table), _cites(*table)))
            table = None
        elif token.type == "inline" and table is not None:
            table.append(token)
        elif token.type == "inline" and (
            tokens[i - 1].type == "paragraph_open" or tokens[i - 1].markup in ("-", "=")
        ):
            text = " ".join(token.content.split())
            introduces = text.rstrip("*_ ").endswith((":", "："))
            following = [t.type for t in tokens[i + 2 : i + 3]]
            if not (introduces and following and following[0] in _LISTED):
                out.append((text, _cites(token)))
    return out


def check_markers(body: str, documents: int) -> str | None:
    """What is wrong with a model's citations, or None. A markdown parser decides
    what is a citation, because a renderer will: a pattern that disagrees with it
    lets a claim through uncited, or ships a marker that links nowhere."""
    if _DEFINITION.search(body):
        return "write no footnote definitions ([^1]: ...); they are added for you."
    known = [str(n) for n in range(1, documents + 1)]
    definitions = "\n".join(f"[^{n}]: x" for n in known)
    tokens = parser().parse(f"{body}\n\n{definitions}\n")
    ends = [i for i, t in enumerate(tokens) if t.type == "footnote_reference_open"]
    if [tokens[i].meta["label"] for i in ends] != known:
        return "a code block is never closed, or HTML runs to the end."
    tokens = tokens[: ends[0]]
    inline = [c for t in tokens for c in t.children or []]
    if any(
        t.type in ("html_block", "html_inline")
        and not _BREAK.fullmatch(t.content.strip())
        for t in [*tokens, *inline]
    ):
        return "write plain markdown: no HTML except <br>; write a bare < as &lt;."
    found = [c.meta["label"] for c in inline if c.type == "footnote_ref"]
    malformed = [
        m[1]
        for c in inline
        if c.type == "text"
        for m in _REF.finditer(c.content)
        if m[1].strip()[:1].isdigit()
    ]
    if bad := sorted({m for m in [*found, *malformed] if m not in known}):
        listed = ", ".join(f"[^{m}]" for m in bad)
        return (
            f"{listed} is not a document. Cite with one number per marker, from "
            f"[^1] to [^{documents}]; for two documents write [^1][^2]."
        )
    if len(found) != len(_NUMBERED.findall(body)):
        return (
            "a [^n] is inside code, escaped or right before a (, where it cites "
            "nothing; move it."
        )
    if any(
        "|" in m[0]
        for t in tokens
        if t.type == "inline"
        for m in _RULE.finditer(t.content)
    ):
        return "a table is broken: its |---| row needs one cell for each column."
    if not found:
        return "the body cites nothing; end each claim with its document's [^n]."
    if bare := [text for text, cites in _claims(tokens) if not cites]:
        quoted = "; ".join(repr(t[:80]) for t in bare[:5])
        return (
            f"no citation in: {quoted}. Every paragraph, list item and table needs "
            "a [^n]; remove what no document supports."
        )
    return None


def resolve_markers(body: str, doc_ids: list[str]) -> tuple[str, list[str]]:
    """`[^n]` to `[^label]`, and the cited documents in order of appearance. Only
    for a body `check_markers` passed: there, every `[^n]` is a citation."""
    cited: dict[str, None] = {}

    def resolve(m: re.Match[str]) -> str:
        doc_id = doc_ids[int(m[1]) - 1]
        cited[doc_id] = None
        return f"[^{label(doc_id)}]"

    # A forge links a bare URL up to the next space, a marker after it included.
    return _NUMBERED.sub(resolve, _URL_MARKER.sub(r"\1 ", body)), list(cited)


def definition(doc_id: str, title: str = "") -> str:
    path = concept_path(doc_id)
    text = link_text(" ".join(title.split()) or path)
    return f"[^{label(doc_id)}]: [{text}](/{link_target(path)})"


_RENDERED = re.compile(r"^\[\^([^\]]+)\]: \[(?:\\.|[^\\\]])*\]\(/([^)\s]*)\)$")


def definition_target(line: str) -> tuple[str, str] | None:
    """The label and concept path of a definition kbforge rendered, else None."""
    m = _RENDERED.match(line)
    return (m[1], unquote(m[2])) if m else None


def with_citations(proposal: ProposedChange, titles: dict[str, str]) -> None:
    """Append the definitions to every concept that cites. `titles` by doc_id."""
    for path, doc_ids in proposal.cited.items():
        if path not in proposal.files or not doc_ids:
            continue
        lines = [definition(i, titles.get(i, "")) for i in doc_ids]
        body = proposal.files[path].rstrip("\n")
        proposal.files[path] = f"{body}\n\n" + "\n".join(lines) + "\n"


def systems(doc_ids: Iterable[str]) -> set[str]:
    return {label(i).partition(":")[0] for i in doc_ids}


def footnotes(body: str, of: set[str]) -> tuple[set[str], list[str]]:
    """The labels a body refers to, and its definition lines in order. Only labels
    of the systems `of` count: a pattern in code (`[^a-z:]`) or a title may look
    like one, and without a definition it renders as the text it is."""
    text = _NEWLINES.sub("\n", body)
    lines = [m[0] for m in _DEFINITION.finditer(text)]
    refs = set(_REF.findall(_DEFINITION.sub("", text)))
    return {r for r in refs if ":" in r and r.partition(":")[0] in of}, lines
