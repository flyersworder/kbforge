"""Reading a long document by pointing at passages (architecture.md §7.6)."""

import pytest

from kbforge.extracts import (
    Extract,
    delete_extracts,
    disjoint,
    excerpt,
    passages,
    read_extracts,
    shares,
    windows,
    write_extracts,
)


def test_passages_are_lines_and_cover_every_word():
    text = "# Head\n\nOne line.\n  indented\n\n\nLast"
    spans = passages(text)
    assert [text[a:b] for a, b in spans] == [
        "# Head",
        "One line.",
        "  indented",
        "Last",
    ]


def test_a_long_line_splits_at_sentences_then_anywhere():
    line = "First one is short. " * 30
    parts = [line[a:b] for a, b in passages(line)]
    assert all(len(p) <= 400 for p in parts) and len(parts) == 2
    assert all(p.rstrip().endswith("short.") for p in parts)
    solid = "x" * 1000
    assert [b - a for a, b in passages(solid)] == [400, 400, 200]


def test_windows_hold_everything_once_within_the_size():
    spans = passages("\n".join(["y" * 90] * 10))
    got = windows(spans, 200)
    assert [i for w in got for i in w] == list(range(10))
    assert [len(w) for w in got] == [2, 2, 2, 2, 2]
    assert windows([(0, 500)], 200) == [range(0, 1)]


@pytest.mark.parametrize(
    ("demands", "budget", "expected"),
    [
        ([10, 10], 100, [10, 10]),
        ([10, 100, 100], 110, [10, 50, 50]),
        ([100, 10, 60], 120, [55, 10, 55]),
        ([], 5, []),
        ([9, 9, 9], 2, [0, 1, 1]),
    ],
)
def test_short_documents_leave_their_room_to_long_ones(demands, budget, expected):
    assert shares(demands, budget) == expected


def test_an_excerpt_is_the_best_passages_in_document_order():
    text = "aaaa\nbbbb\ncccc\ndddd"
    picks = [(15, 19), (0, 4), (5, 9)]
    assert excerpt(text, picks, 100) == ("aaaa\nbbbb\n[…]\ndddd", 0)
    assert excerpt(text, picks, 8) == ("aaaa\n[…]\ndddd", 4)
    assert excerpt(text, picks, 6) == ("aa\n[…]\ndddd", 6)
    assert excerpt(text, [(0, 9), (5, 14)], 100) == ("aaaa\nbbbb\ncccc", 0)
    assert excerpt(text, [], 100) == ("", 0)


def test_the_cache_answers_only_for_the_same_brief(tmp_path):
    e = {"r:a": Extract(content_hash="h", picks=[(0, 4)])}
    assert read_extracts(tmp_path, "t:x", "brief") == {}
    write_extracts(tmp_path, "t:x", "brief", e)
    assert read_extracts(tmp_path, "t:x", "brief") == e
    assert read_extracts(tmp_path, "t:x", "edited") == {}
    [slot] = (tmp_path / "_extracts").iterdir()
    slot.write_text("{torn")
    assert read_extracts(tmp_path, "t:x", "brief") == {}
    delete_extracts(tmp_path, "t:x")
    delete_extracts(tmp_path, "t:x")
    assert not slot.exists()


def test_overlapping_picks_are_counted_once():
    assert disjoint([(0, 6), (0, 6), (2, 8)]) == [(0, 6), (6, 8)]
    assert disjoint([(4, 6), (0, 9)]) == [(4, 6), (0, 4), (6, 9)]
