"""Skip duplicate songs without bending the randomness.

Two tracks count as the same song when their artist and title match after
normalising: case, accents, punctuation and "&" versus "and" are ignored, so
"Roots Rock Reggae" and "Roots, Rock, Reggae" by the same artist match.

The looser "versions" mode also ignores bracketed or dashed version notes
("(Remastered 2011)", "[Live]", " - Radio Edit") and featured-artist credits,
so remasters, live takes and remixes count as the same song.

The artist used is the track artist when Plex has one (compilations), else
the album artist. Tracks without a title are never treated as duplicates.

Fairness: ``drop_duplicates`` runs on an already shuffled list and keeps the
first copy of each song. In a uniform shuffle every copy is equally likely to
come first, so each copy has the same chance of being kept, and the order of
the songs that remain is still a uniform random order.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Hashable, Sequence
from typing import Literal, TypeVar

from .plex.client import PlexTrack

DedupeMode = Literal["exact", "versions"]
T = TypeVar("T", bound=PlexTrack)

_BRACKETED = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")
_DASH_SUFFIX = re.compile(r"\s+[-–—]\s+.*$")
_FEATURING = re.compile(r"\s+(feat|ft|featuring|with)\.?\s+.*$")
_PUNCTUATION = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")


def normalise(text: str, *, loose: bool = False, artist: bool = False) -> str:
    folded = unicodedata.normalize("NFKD", text).casefold()
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    if loose:
        folded = _BRACKETED.sub(" ", folded)
        folded = _FEATURING.sub("", folded) if artist else _DASH_SUFFIX.sub("", folded)
    folded = folded.replace("&", " and ")
    folded = _PUNCTUATION.sub(" ", folded)
    return _SPACES.sub(" ", folded).strip()


def song_key(track: PlexTrack, mode: DedupeMode) -> Hashable:
    loose = mode == "versions"
    title = normalise(track.title or "", loose=loose)
    artist = normalise(track.track_artist or track.artist or "", loose=loose, artist=True)
    if not title:
        return ("untitled", track.rating_key)  # never merge tracks we can't identify
    return (artist, title)


def drop_duplicates(tracks: Sequence[T], mode: DedupeMode) -> tuple[list[T], int]:
    """Keep the first copy of each song in ``tracks``; return the kept list and how many were dropped."""
    seen: set[Hashable] = set()
    kept: list[T] = []
    for track in tracks:
        key = song_key(track, mode)
        if key not in seen:
            seen.add(key)
            kept.append(track)
    return kept, len(tracks) - len(kept)
