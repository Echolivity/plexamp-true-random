"""Create a truly shuffled Plex playlist and verify its order.

Flow: enumerate every track in a music library, shuffle with Fisher-Yates,
create an ordinary Plex playlist in batches, then read the playlist back and
confirm Plex stored exactly the intended order. Nothing here talks to Plex
except through the ``PlexClient`` methods it is given.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from .plex.client import PlexPlaylist, PlexTrack
from .randomizer import RandBelow, shuffle_tracks

DEFAULT_BATCH_SIZE = 200
"""Rating keys per request. Keys travel in the request URL, so batches keep
each URL to a few kilobytes even for libraries of hundreds of thousands of
tracks."""


class PlaylistClient(Protocol):
    """The subset of ``PlexClient`` this module needs."""

    def iter_tracks(self, library_key: str) -> AsyncIterator[PlexTrack]: ...

    async def create_playlist(
        self, title: str, machine_identifier: str, rating_keys: Sequence[str]
    ) -> PlexPlaylist: ...

    async def add_to_playlist(
        self, playlist_key: str, machine_identifier: str, rating_keys: Sequence[str]
    ) -> None: ...

    def iter_playlist_item_keys(self, playlist_key: str) -> AsyncIterator[str]: ...


@dataclass(frozen=True, slots=True)
class Progress:
    stage: str  # "loading" | "shuffling" | "creating" | "verifying"
    done: int
    total: int | None


ProgressCallback = Callable[[Progress], None]


@dataclass(frozen=True, slots=True)
class ShuffledPlaylist:
    playlist_key: str
    title: str
    track_count: int


class EmptyLibraryError(ValueError):
    """The library has no tracks to put in a playlist."""


class PlaylistVerificationError(RuntimeError):
    """Plex did not store the playlist in exactly the intended order.

    ``playlist_key`` identifies the playlist that was created so the user can
    inspect or delete it; this module never deletes anything.
    """

    def __init__(self, message: str, playlist_key: str) -> None:
        super().__init__(message)
        self.playlist_key = playlist_key


def batches(items: Sequence[str], size: int) -> list[Sequence[str]]:
    """Split ``items`` into consecutive slices of at most ``size``."""
    if size < 1:
        raise ValueError("batch size must be at least 1")
    return [items[i : i + size] for i in range(0, len(items), size)]


def describe_mismatch(expected: Sequence[str], actual: Sequence[str]) -> str | None:
    """Return a short description of the first difference, or None if equal."""
    for index, (want, got) in enumerate(zip(expected, actual, strict=False)):
        if want != got:
            return f"position {index + 1} holds track {got}, expected {want}"
    if len(expected) != len(actual):
        return f"playlist has {len(actual)} tracks, expected {len(expected)}"
    return None


async def create_shuffled_playlist(
    client: PlaylistClient,
    *,
    machine_identifier: str,
    library_key: str,
    title: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    randbelow: RandBelow | None = None,
    on_progress: ProgressCallback | None = None,
) -> ShuffledPlaylist:
    """Shuffle every track in a library into a new, verified Plex playlist."""
    report = on_progress or (lambda _: None)

    report(Progress("loading", 0, None))
    tracks: list[PlexTrack] = []
    async for track in client.iter_tracks(library_key):
        tracks.append(track)
        if len(tracks) % 1000 == 0:
            report(Progress("loading", len(tracks), None))
    if not tracks:
        raise EmptyLibraryError("This library has no tracks")
    total = len(tracks)

    report(Progress("shuffling", 0, total))
    order = [track.rating_key for track in shuffle_tracks(tracks, randbelow=randbelow)]
    del tracks

    chunks = batches(order, batch_size)
    report(Progress("creating", 0, total))
    playlist = await client.create_playlist(title, machine_identifier, chunks[0])
    added = len(chunks[0])
    report(Progress("creating", added, total))
    for chunk in chunks[1:]:
        await client.add_to_playlist(playlist.rating_key, machine_identifier, chunk)
        added += len(chunk)
        report(Progress("creating", added, total))

    report(Progress("verifying", 0, total))
    stored: list[str] = []
    async for key in client.iter_playlist_item_keys(playlist.rating_key):
        stored.append(key)
        if len(stored) % 1000 == 0:
            report(Progress("verifying", len(stored), total))
    mismatch = describe_mismatch(order, stored)
    if mismatch:
        raise PlaylistVerificationError(
            f"Plex did not store the shuffled order: {mismatch}", playlist.rating_key
        )
    report(Progress("verifying", total, total))
    return ShuffledPlaylist(playlist.rating_key, playlist.title, total)
