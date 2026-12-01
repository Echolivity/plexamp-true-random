"""Tests for spacing out artists and albums after shuffling."""
from __future__ import annotations

import random
from collections import Counter

import pytest

from plexamp_true_random.spacing import count_violations, space_out


def ident(x):
    return x[0]


def test_reorders_minimally_and_keeps_every_item():
    items = ["a1", "a2", "b1", "c1", "a3", "d1"]
    result = space_out(items, ident, window=1)
    assert result == ["a1", "b1", "a2", "c1", "a3", "d1"]
    assert Counter(result) == Counter(items)


def test_already_spaced_input_is_unchanged():
    items = ["a1", "b1", "c1", "a2", "b2", "c2"]
    assert space_out(items, ident, window=2) == items


def test_same_key_items_keep_their_relative_order():
    rng = random.Random(7)
    items = [f"{rng.choice('abcdefgh')}{i}" for i in range(2000)]
    result = space_out(items, ident, window=3)
    for letter in "abcdefgh":
        assert [x for x in result if x[0] == letter] == [x for x in items if x[0] == letter]


def test_rule_holds_whenever_it_is_possible():
    rng = random.Random(1)
    items = [f"{rng.choice('abcdefghijklmnopqrst')}{i}" for i in range(20_000)]
    result = space_out(items, ident, window=5)
    assert Counter(result) == Counter(items)
    assert count_violations(items, ident, 5) > 1000
    # Only the very end can be forced, when few distinct artists remain.
    assert count_violations(result, ident, 5) <= 5


def test_impossible_rule_still_returns_everything():
    items = ["a1", "a2", "a3", "b1"]
    result = space_out(items, ident, window=2)
    assert Counter(result) == Counter(items)
    assert result[:2] == ["a1", "b1"]


def test_dominant_artist_stays_fast_and_complete():
    items = [f"a{i}" for i in range(100_000)] + [f"{c}{i}" for i in range(2000) for c in "bc"]
    random.Random(3).shuffle(items)
    result = space_out(items, ident, window=3)
    assert len(result) == len(items)
    assert Counter(result) == Counter(items)


def test_window_must_be_positive():
    with pytest.raises(ValueError):
        space_out(["a"], ident, window=0)
