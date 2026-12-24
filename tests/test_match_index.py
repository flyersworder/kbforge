"""The index behind grounding rules may only skip documents the exact pattern
would not match (architecture.md §7.1): a match it dropped would silently change
what a concept is built from."""

import random
import re
import sys
from datetime import UTC, datetime

from kbforge import grounding
from kbforge.grounding import GroundingConfig, MatchIndex, resolve_all
from kbforge.models import CanonicalDocument, ResourceAnchor
from kbforge.tagging import nfc, phrase_pattern, phrase_words, words


def _doc(system, native_id, title, text, **structured):
    return CanonicalDocument(
        anchor=ResourceAnchor(
            system=system,
            native_id=native_id,
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
            content_hash=native_id,
        ),
        doc_id=f"{system}:{native_id}",
        title=title,
        text=text,
        structured=structured,
    )


def _rule(system, *match):
    of = {"for": {"system": "p"}, "from": {"system": system}}
    return {**of, "match": list(match), "newest": 9}


def _cfg(*match):
    return GroundingConfig.model_validate({"rules": [_rule("w", *match)]})


def _may_match(phrase: str, text: str) -> bool:
    wanted = phrase_words(phrase)
    return wanted is None or wanted <= words(nfc(text))


def test_no_pair_of_characters_the_pattern_equates_is_told_apart():
    """Every code point. Where `re` ignores case, `lower`, `upper` and `casefold`
    each disagree with it somewhere."""
    every = [chr(c) for c in range(sys.maxunicode + 1) if not 0xD800 <= c < 0xE000]
    cased = [c for c in every if {c.lower(), c.upper(), c.casefold()} != {c}]
    plain = [c for c in every if {c.lower(), c.upper(), c.casefold()} == {c}]
    text = "".join(cased)
    anything_plain = re.compile(
        "[" + "".join(re.escape(c) for c in plain) + "]", re.IGNORECASE
    )
    assert not anything_plain.search(text), "a caseless character matches itself only"
    pairs = [
        (a, b)
        for a in cased
        for b in re.findall(re.escape(a), text, re.IGNORECASE)
        if a != b
    ]
    assert len(pairs) > 2500 and ("K", "\u212a") in pairs and ("i", "\u0131") in pairs
    for a, b in pairs:
        # As NFC leaves them, alone and inside a word.
        for phrase, body in ((a, b), (f"x{a}y", f"x{b}y"), (f"{a} z", f"{b} z")):
            if phrase_pattern(phrase).search(nfc(body)):
                assert _may_match(phrase, body), (phrase, body)


ATOMS = [
    *("sic", "SiC", "C++", "c++", "800 V (DC)", "imc-300", "IMC_300", "_", "+", "++"),
    *("é", "e\u0301", "É", "straße", "STRASSE", "ß", "ẞ", "İ", "i", "ı", "I", "ſ", "s"),
    *("K", "\u212a", "ς", "Σ", "σ", "ι", "\u0345", "\u1fbe", "Ι", "ᾳ", "ŉ", "ǰ", "ﬁ"),
    *(" ", "  ", "\n", "-", ".", "名", "\u200b", "\u0301", "\u0307", "9", "٣"),
]


def test_random_phrases_never_lose_a_match():
    rng = random.Random(30)
    found = pruned = 0
    for _ in range(60_000):
        phrase = "".join(rng.choices(ATOMS, k=rng.randint(1, 4)))
        if not phrase.strip():
            continue
        near = phrase if rng.random() < 0.5 else phrase.swapcase()
        around = [*rng.choices(ATOMS, k=2), near, *rng.choices(ATOMS, k=2)]
        text = rng.choice(["", " "]).join(around)
        if phrase_pattern(phrase).search(nfc(text)):
            found += 1
            assert _may_match(phrase, text), (phrase, text)
        elif not _may_match(phrase, text):
            pruned += 1
    assert found > 5000 and pruned > 5000


def test_a_run_with_the_index_selects_exactly_what_a_scan_does():
    rng = random.Random(7)
    text = [" ".join(rng.choices(ATOMS, k=12)) for _ in range(150)]
    docs = [_doc("w", f"{n}", rng.choice(ATOMS), t) for n, t in enumerate(text)]
    docs += [_doc("v", f"{n}", "News", t) for n, t in enumerate(text[:40])]
    docs += [_doc("other", "x", "sic", "sic"), _doc("w", "gone", "sic", "sic")]
    docs[-1].deleted = True
    owners = [
        _doc("p", f"o{n}", " ".join(rng.choices(ATOMS, k=2)), "x", tags=["sic", "C++"])
        for n in range(80)
    ]
    by_id = {d.doc_id: d for d in [*docs, *owners]}
    # Two rules that share a source system, and one with a system of its own.
    rules = [_rule("w", "{title}", "{tags}"), _rule("v", "sic"), _rule("w", "imc-300")]
    cfg = GroundingConfig.model_validate({"rules": rules})
    index = MatchIndex(cfg, by_id)
    cited = 0
    for owner in owners:
        scan = resolve_all(owner, cfg, by_id, {})
        assert resolve_all(owner, cfg, by_id, {}, index) == scan
        cited += len(scan[0])
        assert {d.anchor.system for d in scan[0]} == {"w", "v"}
    assert cited > 100


def test_only_documents_holding_the_words_are_searched(monkeypatch):
    docs = [_doc("w", str(n), "News", f"about part{n}") for n in range(200)]
    owner = _doc("p", "part7", "Seven", "x")
    by_id = {d.doc_id: d for d in [*docs, owner, _doc("p", "part8", "Eight", "x")]}
    cfg = _cfg("{native_id}")
    index = MatchIndex(cfg, by_id)
    assert [d.doc_id for d in index.documents("w", ["part7"])] == ["w:7"]
    assert index.documents("w", ["part7 part8"]) == [], "every word, not any"
    searched: list[str] = []
    real = grounding.nfc
    monkeypatch.setattr(grounding, "nfc", lambda t: searched.append(t) or real(t))
    kept, _ = resolve_all(owner, cfg, by_id, {}, index)
    assert [d.doc_id for d in kept] == ["w:7"] and len(searched) == 1


def test_a_phrase_the_index_was_not_built_for_scans():
    """An owner outside `by_id`: its words were never looked for."""
    docs = [_doc("w", "a", "News", "about zeta"), _doc("w", "b", "News", "nothing")]
    by_id = {d.doc_id: d for d in docs}
    cfg = _cfg("{native_id}")
    owner = _doc("p", "zeta", "Z", "x")
    kept, _ = resolve_all(owner, cfg, by_id, {}, MatchIndex(cfg, by_id))
    assert [d.doc_id for d in kept] == ["w:a"]


def test_a_phrase_with_no_words_scans():
    docs = [_doc("w", "a", "News", "a ++ b"), _doc("w", "b", "News", "a b")]
    owner = _doc("p", "o", "O", "x")
    by_id = {d.doc_id: d for d in [*docs, owner]}
    cfg = _cfg("++")
    kept, _ = resolve_all(owner, cfg, by_id, {}, MatchIndex(cfg, by_id))
    assert [d.doc_id for d in kept] == ["w:a"]
