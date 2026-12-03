"""Skip duplicate songs without bending the randomness.

Two tracks count as the same song when their artist and title match after
normalising: case, accents, punctuation and "&" versus "and" are ignored, so
"Roots Rock Reggae" and "Roots, Rock, Reggae" by the same artist match.

The looser "versions" mode also ignores bracketed or dashed version notes
("(Remastered 2011)", "[Live]", " - Radio Edit") and featured-artist credits,
so remasters, live takes and remixes count as the same song.

The "artist" mode keeps one track per artist. Featured-artist credits are
ignored, so "Artist feat. Guest" counts as Artist. Tracks with no known
artist, or credited only to "Various Artists", are never merged.

The artist used is the track artist when Plex has one (compilations), else
the album artist. Tracks without a title are never treated as duplicates.

Fairness: ``shuffle_unique`` shuffles, keeps the first copy of each song
(or artist), then shuffles the survivors again with fresh randomness.

* In a uniform shuffle every copy is equally likely to come first, so each
  copy has the same chance of being kept.
* The second shuffle is needed for the order. Without it, a song or artist
  with more copies tends to appear earlier, because its earliest copy sets its
  position (three tracks by one artist and one by another put the first
  artist ahead 3 times in 4). After it, every order of the kept tracks is
  equally likely, and the first N are a uniform sample of distinct songs.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Hashable, Sequence
from typing import Literal, TypeVar

from .plex.client import PlexTrack
from .randomizer import RandBelow, fisher_yates, secure_randbelow

DedupeMode = Literal["exact", "versions", "artist"]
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


_UNKNOWN_ARTISTS = {"", "various artists", "various", "va", "unknown artist"}


def song_key(track: PlexTrack, mode: DedupeMode) -> Hashable:
    if mode == "artist":
        name = normalise(track.track_artist or track.artist or "", loose=True, artist=True)
        if name in _UNKNOWN_ARTISTS:
            return ("unknown artist", track.rating_key)  # never merge tracks we can't attribute
        return ("artist", name)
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


def shuffle_unique(
    tracks: Sequence[T], mode: DedupeMode, randbelow: RandBelow | None = None
) -> tuple[list[T], int]:
    """Return one uniformly chosen copy of each song (or artist), in uniform random order."""
    source = randbelow or secure_randbelow
    kept, dropped = drop_duplicates(fisher_yates(tracks, source), mode)
    return fisher_yates(kept, source), dropped
