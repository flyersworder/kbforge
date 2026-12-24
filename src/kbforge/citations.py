"""Per-claim citations as OKF footnotes (§5.1, architecture.md §7.6).

A footnote's label is the `id` of the `sources` entry it cites. The model writes
short markers (`[^2]`), kbforge turns them into labels and writes every
definition, and `validate` binds both to `sources`: a synthesizer can say which
document supports a claim, but never invent one."""

from __future__ import annotations

import re
from urllib.parse import unquote

from kbforge.models import ProposedChange
from kbforge.related import link_target, link_text
from kbforge.synthesize import concept_path, label

_REF = re.compile(r"\[\^([^\]\n]*)\]")
_DEFINITION = re.compile(r"^ {0,3}\[\^([^\]\n]*)\]:.*$", re.MULTILINE)
_NESTED_DEFINITION = re.compile(
    r"^[ \t]*(?:(?:>|[-*+]|\d{1,9}[.)])[ \t]*)*\[\^[^\]\n]*\]:.*$", re.MULTILINE
)
"""Any line that renders as a definition, inside a quote or list item too. The
first definition of a label wins, so one kbforge did not write replaces its link."""
_FENCE = re.compile(r"^ {0,3}(`{3,}(?!.*`)|~{3,})")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+")
_NOT_A_CLAIM = re.compile(r"^ {0,3}(?:#{1,6}(?:\s|$)|<!--|(?:[-*_]\s*){3,}$)")


def _masked(text: str) -> str:
    """`text` with code blanked out, every offset unchanged."""
    out: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        mark = _FENCE.match(line)
        blank = re.sub(r"\S", " ", line)
        if fence:
            out.append(blank)
            if mark and mark[1].startswith(fence) and not line[mark.end() :].strip():
                fence = ""
        elif mark:
            out.append(blank)
            fence = mark[1]
        else:
            out.append(line)
    return _CODE_SPAN.sub(lambda m: re.sub(r"\S", " ", m[0]), "".join(out))


def strip_definitions(body: str) -> str:
    """Drop definitions a model wrote: kbforge writes them."""
    masked = _masked(body)
    for m in reversed(list(_DEFINITION.finditer(masked))):
        body = body[: m.start()] + body[m.end() :]
    return body.strip()


def _claims(body: str) -> list[str]:
    """The blocks that must cite something: paragraphs, list items and tables.
    Not headings, rules, code, or a line that only introduces a list."""
    blocks: list[list[str]] = []
    open_block = False
    for line in _masked(body).splitlines():
        if not line.strip() or _NOT_A_CLAIM.match(line):
            open_block = False
        elif _ITEM.match(line) or not open_block:
            blocks.append([line.strip()])
            open_block = True
        else:
            blocks[-1].append(line.strip())
    texts = [" ".join(b) for b in blocks]
    return [t for t in texts if not t.rstrip("*_ ").endswith(":")]


def check_markers(body: str, documents: int) -> str | None:
    """What is wrong with a model's citations, or None."""
    masked = _masked(body)
    if _NESTED_DEFINITION.search(masked):
        return "write no footnote definitions ([^1]: ...); they are added for you."
    found = _REF.findall(masked)
    known = {str(n) for n in range(1, documents + 1)}
    bad = sorted({m for m in found if m not in known})
    if bad:
        listed = ", ".join(f"[^{m}]" for m in bad)
        return (
            f"{listed} is not a document. Cite with one number per marker, from "
            f"[^1] to [^{documents}]; for two documents write [^1][^2]."
        )
    if not found:
        return "the body cites nothing; end each claim with its document's [^n]."
    bare = [t for t in _claims(body) if not _REF.search(t)]
    if bare:
        quoted = "; ".join(repr(t[:80]) for t in bare[:5])
        return (
            f"no citation in: {quoted}. Every paragraph, list item and table needs "
            "a [^n]; remove what no document supports."
        )
    return None


def resolve_markers(body: str, doc_ids: list[str]) -> tuple[str, list[str]]:
    """`[^n]` to `[^label]`, and the cited documents in order of appearance."""
    cited: dict[str, None] = {}
    parts: list[str] = []
    at = 0
    for m in _REF.finditer(_masked(body)):
        doc_id = doc_ids[int(m[1]) - 1]
        cited[doc_id] = None
        parts += [body[at : m.start()], f"[^{label(doc_id)}]"]
        at = m.end()
    return "".join([*parts, body[at:]]), list(cited)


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


def footnotes(body: str) -> tuple[set[str], list[str]]:
    """The labels a body refers to, and its definition lines in order."""
    masked = _masked(body)
    lines = [body[m.start() : m.end()] for m in _NESTED_DEFINITION.finditer(masked)]
    return set(_REF.findall(_NESTED_DEFINITION.sub("", masked))), lines
