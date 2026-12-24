"""Deterministic phrase matching: one rule shared by grounding rules and keyword
tags, so "this document mentions X" cannot mean two things.

Case-insensitive, on word boundaries, after NFC normalization, and always
literal: a phrase like `C++` or `800 V (DC)` is escaped, never read as a regex."""

from __future__ import annotations

import re
import unicodedata


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def phrase_pattern(phrase: str) -> re.Pattern[str]:
    # `(?<!\w)`/`(?!\w)` rather than `\b`: `\b` needs a word character on one
    # side, so it never matches around a phrase that starts or ends in `+`.
    return re.compile(rf"(?<!\w){re.escape(nfc(phrase))}(?!\w)", re.IGNORECASE)


_WORD = re.compile(r"\w+")
_IOTA = frozenset("\u0345\u03b9\u0399\u1fbe")
"""One case-insensitive class that holds a non-word character (the combining
iota), so a phrase with any of them splits into words differently than its match."""


def _key(word: str) -> str:
    """Equal for any two words the pattern equates; also for some it does not,
    which only costs a search. `lower` then `upper`, since each alone keeps apart
    some pairs that `re.IGNORECASE` does not."""
    return word.replace("\u0130", "i").lower().upper()


def words(text: str) -> set[str]:
    """The words of an NFC text, as keys for `phrase_words`."""
    return {_key(w) for w in set(_WORD.findall(text))}


def phrase_words(phrase: str) -> frozenset[str] | None:
    """What `words(text)` holds whenever `phrase_pattern(phrase)` matches `text`:
    the pattern's ends are word boundaries, so each word of the phrase is a whole
    word there. None when that says nothing, and only a search can tell."""
    text = nfc(phrase)
    if not _IOTA.isdisjoint(text):
        return None
    return frozenset(words(text)) or None


def keyword_tags(
    vocabulary: dict[str, list[str]] | None, title: str, text: str
) -> list[str]:
    """The vocabulary tags with a phrase in `title` or `text`, sorted. Pure."""
    if not vocabulary:
        return []
    haystack = nfc(f"{title}\n{text}")
    return sorted(
        tag
        for tag, phrases in vocabulary.items()
        if any(phrase_pattern(p).search(haystack) for p in phrases)
    )
