"""Create a truly shuffled Plex playlist and verify its order.

Flow: enumerate the tracks in a music library (optionally filtered by Plex),
shuffle with Fisher-Yates, optionally keep a random sample and space out
artists or albums, write an ordinary Plex playlist in batches (new, or replacing
the contents of one this app made), then read the playlist back and confirm
Plex stored exactly the intended order. Nothing here talks to Plex except
through the ``PlexClient`` methods it is given.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Hashable, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from .dedupe import DedupeMode, drop_duplicates
from .plex.client import PlexError, PlexPlaylist, PlexTrack
from .randomizer import RandBelow, shuffle_tracks
from .spacing import space_out

DEFAULT_BATCH_SIZE = 200
"""Rating keys per request. Keys travel in the request URL, so batches keep
each URL to a few kilobytes even for libraries of hundreds of thousands of
tracks."""

APP_MARKER = "Made by Plexamp True Random."
"""Stored as the summary of playlists this app creates. Only playlists carrying
it can be replaced."""


class PlaylistClient(Protocol):
    """The subset of ``PlexClient`` this module needs."""

    def iter_tracks(
        self, library_key: str, filters: Sequence[tuple[str, str]] = ()
    ) -> AsyncIterator[PlexTrack]: ...

    async def create_playlist(
        self, title: str, machine_identifier: str, rating_keys: Sequence[str]
    ) -> PlexPlaylist: ...

    async def add_to_playlist(
        self, playlist_key: str, machine_identifier: str, rating_keys: Sequence[str]
    ) -> None: ...

    def iter_playlist_item_keys(self, playlist_key: str) -> AsyncIterator[str]: ...

    async def list_audio_playlists(self) -> list[PlexPlaylist]: ...

    async def clear_playlist(self, playlist_key: str) -> None: ...

    async def set_playlist_summary(self, playlist_key: str, summary: str) -> None: ...

    async def existing_rating_keys(self, rating_keys: Sequence[str]) -> set[str]: ...


@dataclass(frozen=True, slots=True)
class Spacing:
    by: Literal["artist", "album"]
    window: int


@dataclass(frozen=True, slots=True)
class PlaylistOptions:
    filters: Sequence[tuple[str, str]] = ()
    limit: int | None = None
    spacing: Spacing | None = None
    replace_playlist_key: str | None = None
    dedupe: DedupeMode | None = None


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
    duplicates_skipped: int = 0


class EmptyLibraryError(ValueError):
    """No tracks matched, so there is nothing to put in a playlist."""


class ReplaceRefusedError(ValueError):
    """The playlist to replace is missing, smart, or was not made by this app."""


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


def spacing_key(track: PlexTrack, by: str) -> Hashable:
    """Key for spacing. Tracks with unknown artist or album are never held back."""
    if by == "album":
        value: Hashable = track.album_key or (
            (track.artist or "").casefold(), (track.album or "").casefold()
        )
        missing = not track.album_key and not track.album
    else:
        artist = track.track_artist or track.artist or ""
        value, missing = artist.casefold(), not artist
    return ("unknown", track.rating_key) if missing else value


def find_replaceable(playlists: Sequence[PlexPlaylist], playlist_key: str) -> PlexPlaylist:
    playlist = next((p for p in playlists if p.rating_key == playlist_key), None)
    if playlist is None:
        raise ReplaceRefusedError("The playlist to replace no longer exists")
    if playlist.smart:
        raise ReplaceRefusedError("Smart playlists cannot be replaced")
    if not playlist.summary.startswith(APP_MARKER):
        raise ReplaceRefusedError("Only playlists made by this app can be replaced")
    return playlist


def describe_mismatch(expected: Sequence[str], actual: Sequence[str]) -> str | None:
    """Return a short description of the first difference, or None if equal."""
    for index, (want, got) in enumerate(zip(expected, actual, strict=False)):
        if want != got:
            return f"position {index + 1} holds track {got}, expected {want}"
    if len(expected) != len(actual):
        return f"playlist has {len(actual)} tracks, expected {len(expected)}"
    return None


async def load_tracks(
    client: PlaylistClient,
    library_key: str,
    filters: Sequence[tuple[str, str]],
    report: ProgressCallback,
) -> list[PlexTrack]:
    """Read every matching track, reporting progress every 1,000."""
    report(Progress("loading", 0, None))
    tracks: list[PlexTrack] = []
    async for track in client.iter_tracks(library_key, filters):
        tracks.append(track)
        if len(tracks) % 1000 == 0:
            report(Progress("loading", len(tracks), None))
    if not tracks:
        raise EmptyLibraryError("No tracks match")
    return tracks


async def write_and_verify(
    client: PlaylistClient,
    *,
    machine_identifier: str,
    order: Sequence[str],
    title: str,
    target: PlexPlaylist | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    report: ProgressCallback,
) -> ShuffledPlaylist:
    """Write ``order`` into a new playlist (or replace ``target``'s tracks), then check it."""
    total = len(order)
    chunks = batches(order, batch_size)
    report(Progress("creating", 0, total))
    if target is None:
        playlist = await client.create_playlist(title, machine_identifier, chunks[0])
        try:
            await client.set_playlist_summary(playlist.rating_key, APP_MARKER)
        except PlexError:
            pass  # the playlist is fine; it just won't be offered for replacing later
        remaining = chunks[1:]
        added = len(chunks[0])
    else:
        report(Progress("clearing", 0, total))
        await client.clear_playlist(target.rating_key)
        playlist, remaining, added = target, chunks, 0
    report(Progress("creating", added, total))
    for chunk in remaining:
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


async def create_shuffled_playlist(
    client: PlaylistClient,
    *,
    machine_identifier: str,
    library_key: str,
    title: str,
    options: PlaylistOptions | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    randbelow: RandBelow | None = None,
    on_progress: ProgressCallback | None = None,
) -> ShuffledPlaylist:
    """Shuffle matching tracks into a new or replaced, verified Plex playlist."""
    options = options or PlaylistOptions()
    report = on_progress or (lambda _: None)
    if options.limit is not None and options.limit < 1:
        raise ValueError("limit must be at least 1")

    target: PlexPlaylist | None = None
    if options.replace_playlist_key:
        target = find_replaceable(
            await client.list_audio_playlists(), options.replace_playlist_key
        )

    tracks = await load_tracks(client, library_key, options.filters, report)
    report(Progress("shuffling", 0, len(tracks)))
    shuffled = shuffle_tracks(tracks, randbelow=randbelow)
    del tracks
    duplicates = 0
    if options.dedupe:
        # Keep each song's first copy in the shuffle: every copy is equally likely to be kept.
        shuffled, duplicates = drop_duplicates(shuffled, options.dedupe)
    if options.limit is not None:
        del shuffled[options.limit :]  # the first N of a uniform shuffle is a uniform sample
    if options.spacing is not None:
        by = options.spacing.by
        shuffled = space_out(shuffled, lambda t: spacing_key(t, by), options.spacing.window)
    order = [track.rating_key for track in shuffled]
    del shuffled
    written = await write_and_verify(
        client,
        machine_identifier=machine_identifier,
        order=order,
        title=title,
        target=target,
        batch_size=batch_size,
        report=report,
    )
    return replace(written, duplicates_skipped=duplicates)
