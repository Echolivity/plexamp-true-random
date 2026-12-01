"""Unbiased playlist randomization primitives.

This module has no network, Plex client, or I/O dependencies. It shuffles
whatever objects it is given and returns them in a new list.

Guarantees for every function here:

* The result is a permutation of the input: every element appears exactly as
  many times as it did in the input, and the very same objects are returned
  (nothing is copied, rebuilt, or modified).
* The input collection is never mutated.
* Duplicate elements (for example two ``PlexTrack`` records that share a
  ``rating_key``) are treated as independent positions and are all kept.
  Nothing is deduplicated; callers that want unique tracks must deduplicate
  explicitly before shuffling.
* With the default random source, every one of the ``n!`` orderings is equally
  likely.
"""
from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from .plex.client import PlexTrack

T = TypeVar("T")
RandBelow = Callable[[int], int]
"""A bounded random source: ``randbelow(n)`` returns an int in ``[0, n)``."""


def secure_randbelow(upper: int) -> int:
    """Return a cryptographically strong integer in range(0, upper).

    Delegates to :func:`secrets.randbelow`, which uses rejection sampling over
    the operating system CSPRNG, so the result has no modulo bias.
    """
    if upper <= 0:
        raise ValueError("upper must be greater than zero")
    return secrets.randbelow(upper)


def fisher_yates(items: Iterable[T], randbelow: RandBelow = secure_randbelow) -> list[T]:
    """Return a uniformly shuffled copy of ``items`` using Fisher-Yates.

    ``items`` may be any iterable, including a generator; it is consumed once
    into the list that becomes the result, so no further copies are made.
    Runs in O(n) time and calls ``randbelow`` exactly ``n - 1`` times, with
    bounds ``n, n - 1, ..., 2`` in that order.

    ``randbelow`` must return an unbiased integer in ``[0, upper)``. A value
    outside that range raises :class:`ValueError` rather than producing a
    corrupted ordering.
    """
    result = list(items)
    for index in range(len(result) - 1, 0, -1):
        other = randbelow(index + 1)
        if not 0 <= other <= index:
            raise ValueError(
                f"randbelow({index + 1}) returned out-of-range value {other}"
            )
        result[index], result[other] = result[other], result[index]
    return result


def shuffle_tracks(
    tracks: Iterable[PlexTrack],
    *,
    randbelow: RandBelow | None = None,
) -> list[PlexTrack]:
    """Return Plex tracks in a new, uniformly random order.

    The returned list holds the original ``PlexTrack`` objects; rating keys and
    metadata are untouched, tracks with missing optional metadata are kept,
    and duplicate rating keys are preserved (see the module docstring).

    ``randbelow`` defaults to :func:`secure_randbelow`. Pass a deterministic
    source only for testing.
    """
    return fisher_yates(tracks, randbelow or secure_randbelow)
