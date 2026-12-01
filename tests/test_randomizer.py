"""Tests for the Fisher-Yates randomization engine. No Plex server is needed."""
from __future__ import annotations

import itertools
import time
from collections import Counter
from collections.abc import Iterator

import pytest

from plexamp_true_random.plex.client import PlexTrack
from plexamp_true_random.randomizer import (
    fisher_yates,
    secure_randbelow,
    shuffle_tracks,
)


class ScriptedRandom:
    """Deterministic randbelow that replays fixed answers and records bounds."""

    def __init__(self, answers: list[int]) -> None:
        self._answers = iter(answers)
        self.bounds: list[int] = []

    def __call__(self, upper: int) -> int:
        self.bounds.append(upper)
        return next(self._answers)


def make_track(rating_key: str, **overrides: object) -> PlexTrack:
    fields: dict[str, object] = {
        "rating_key": rating_key,
        "title": f"Track {rating_key}",
        "artist": "Artist",
        "album": "Album",
        "duration_ms": 180_000,
        "track_number": 1,
        "disc_number": 1,
        "guid": f"plex://track/{rating_key}",
    }
    fields.update(overrides)
    return PlexTrack(**fields)  # type: ignore[arg-type]


def keys(tracks: list[PlexTrack]) -> list[str]:
    return [track.rating_key for track in tracks]


# --- Functional correctness -------------------------------------------------


def test_empty_and_single_item_sequences():
    assert fisher_yates([]) == []
    assert fisher_yates([42]) == [42]


def test_empty_and_single_track_never_call_random_source():
    source = ScriptedRandom([])
    assert shuffle_tracks([], randbelow=source) == []
    only = make_track("1")
    result = shuffle_tracks([only], randbelow=source)
    assert result == [only]
    assert result[0] is only
    assert source.bounds == []


def test_shuffle_preserves_all_items():
    source = ["a", "b", "c", "d", "e"]
    result = fisher_yates(source)
    assert sorted(result) == sorted(source)
    assert source == ["a", "b", "c", "d", "e"]


def test_injected_random_source_controls_swaps():
    assert fisher_yates([0, 1, 2, 3], lambda upper: 0) == [1, 2, 3, 0]


def test_tracks_are_reordered_by_scripted_swaps():
    tracks = [make_track(k) for k in "abcd"]
    result = shuffle_tracks(tracks, randbelow=ScriptedRandom([1, 2, 0]))
    assert keys(result) == ["d", "a", "c", "b"]


def test_original_objects_and_metadata_are_preserved():
    tracks = [
        make_track("10"),
        make_track("11", artist=None, album=None, duration_ms=None),
        make_track("12", track_number=None, disc_number=None, guid=None),
    ]
    snapshot = [
        (t.rating_key, t.title, t.artist, t.album, t.duration_ms,
         t.track_number, t.disc_number, t.guid)
        for t in tracks
    ]
    result = shuffle_tracks(tracks)
    assert Counter(map(id, result)) == Counter(map(id, tracks))
    assert Counter(keys(result)) == Counter(keys(tracks))
    after = [
        (t.rating_key, t.title, t.artist, t.album, t.duration_ms,
         t.track_number, t.disc_number, t.guid)
        for t in tracks
    ]
    assert after == snapshot


def test_input_collection_is_not_mutated():
    tracks = [make_track(str(i)) for i in range(20)]
    original = list(tracks)
    result = shuffle_tracks(tracks, randbelow=lambda upper: 0)
    assert tracks == original
    assert result is not tracks


def test_tuple_input_is_supported():
    tracks = tuple(make_track(str(i)) for i in range(5))
    result = shuffle_tracks(tracks)
    assert isinstance(result, list)
    assert Counter(keys(result)) == Counter(keys(list(tracks)))


def test_duplicate_records_are_kept_not_deduplicated():
    first = make_track("7")
    same_key = make_track("7", title="Same key, different record")
    tracks = [first, make_track("8"), first, same_key]
    result = shuffle_tracks(tracks)
    assert len(result) == 4
    assert Counter(keys(result)) == Counter({"7": 3, "8": 1})
    assert sum(t is first for t in result) == 2
    assert sum(t is same_key for t in result) == 1


def test_generator_input_is_consumed_once():
    pulled: list[int] = []

    def generate() -> Iterator[PlexTrack]:
        for i in range(6):
            pulled.append(i)
            yield make_track(str(i))

    result = shuffle_tracks(generate())
    assert pulled == [0, 1, 2, 3, 4, 5]
    assert sorted(keys(result)) == ["0", "1", "2", "3", "4", "5"]


# --- Algorithm correctness ---------------------------------------------------


def test_random_source_receives_descending_bounds():
    source = ScriptedRandom([0] * 5)
    fisher_yates(range(6), source)
    assert source.bounds == [6, 5, 4, 3, 2]


def test_max_index_choice_leaves_order_unchanged():
    # Choosing the current index every time means every swap is a no-op.
    assert fisher_yates(range(6), lambda upper: upper - 1) == list(range(6))


def test_intermediate_index_choices():
    # n=5: index4<->2, index3<->1, index2<->1, index1<->0
    source = ScriptedRandom([2, 1, 1, 0])
    assert fisher_yates(["a", "b", "c", "d", "e"], source) == ["e", "a", "d", "b", "c"]


@pytest.mark.parametrize("bad_value", [-1, 2])
def test_out_of_range_choices_are_rejected(bad_value):
    with pytest.raises(ValueError, match="out-of-range"):
        fisher_yates([1, 2], lambda upper: bad_value)


def test_invalid_random_source_is_rejected():
    with pytest.raises(ValueError, match="out-of-range"):
        fisher_yates([1, 2], lambda upper: upper)


def test_secure_randbelow_stays_in_bounds():
    assert secure_randbelow(1) == 0
    for upper in (2, 3, 7, 250_000):
        assert all(0 <= secure_randbelow(upper) < upper for _ in range(200))
    with pytest.raises(ValueError):
        secure_randbelow(0)


def test_every_choice_sequence_yields_a_distinct_permutation():
    """Exhaustive check that choices map one-to-one onto permutations.

    For n items there are n! possible sequences of randbelow answers. If each
    yields a different permutation, then a uniform random source makes every
    permutation equally likely. This is the deterministic core of the
    uniformity guarantee.
    """
    n = 5
    items = list(range(n))
    choice_ranges = [range(upper) for upper in range(n, 1, -1)]
    outcomes = {
        tuple(fisher_yates(items, ScriptedRandom(list(choices))))
        for choices in itertools.product(*choice_ranges)
    }
    assert outcomes == set(itertools.permutations(items))


# --- Statistical sanity ------------------------------------------------------


def test_secure_shuffle_distribution_is_roughly_uniform():
    """Sanity check only; the exhaustive test above is the real guarantee.

    60,000 shuffles of 3 items: each of 6 orderings expects 10,000 hits with a
    standard deviation of about 91. A +/-10% band is over 10 sigma wide, so a
    correct implementation will practically never fail here, while a biased
    one (e.g. the naive "swap with any index" variant) is off by about 11%.
    """
    trials = 60_000
    counts = Counter(tuple(fisher_yates("abc")) for _ in range(trials))
    expected = trials / 6
    assert len(counts) == 6
    for permutation, count in counts.items():
        assert abs(count - expected) < expected * 0.10, (permutation, count)


# --- Large library -----------------------------------------------------------


def test_large_library_of_250k_tracks():
    size = 250_000
    tracks = [make_track(str(i)) for i in range(size)]
    original_order = keys(tracks)

    started = time.perf_counter()
    result = shuffle_tracks(tracks)
    elapsed = time.perf_counter() - started
    print(f"\nshuffled {size:,} tracks in {elapsed:.3f}s")

    assert len(result) == size
    assert Counter(keys(result)) == Counter(original_order)
    assert Counter(map(id, result)) == Counter(map(id, tracks))
    assert keys(tracks) == original_order
    assert keys(result) != original_order
