"""Create a truly shuffled Plex playlist and verify its order.

Flow: enumerate the tracks in a music library (optionally filtered by Plex),
shuffle with Fisher-Yates, optionally skip duplicates or keep one track per
artist and keep a random sample, write an ordinary Plex playlist in batches (new, or replacing
the contents of one this app made), then read the playlist back and confirm
Plex stored exactly the intended order. Nothing here talks to Plex except
through the ``PlexClient`` methods it is given.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from .dedupe import DedupeMode, shuffle_unique
from .plex.client import PlexError, PlexPlaylist, PlexTrack
from .randomizer import RandBelow, shuffle_tracks
from .receipts import coverage, fingerprint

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

    async def count_tracks(
        self, library_key: str, filters: Sequence[tuple[str, str]] = ()
    ) -> int: ...

    async def list_audio_playlists(self) -> list[PlexPlaylist]: ...

    async def clear_playlist(self, playlist_key: str) -> None: ...

    async def set_playlist_summary(self, playlist_key: str, summary: str) -> None: ...

    async def existing_rating_keys(self, rating_keys: Sequence[str]) -> set[str]: ...


class Journal(Protocol):
    """Records an intended order before writing so an interrupted write can be resumed."""

    def begin(
        self, title: str, machine_identifier: str, order: list[str], playlist_key: str | None,
        cover: dict[str, Any] | None = None,
    ) -> Callable[[str], None]: ...

    def finish(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PlaylistOptions:
    filters: Sequence[tuple[str, str]] = ()
    limit: int | None = None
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
    # For the verification receipt (see receipts.py):
    order: tuple[str, ...] = ()
    labels: tuple[tuple[str, str], ...] = ()  # (title, artist) per position
    cover: dict[str, Any] | None = None
    readback_sha256: str = ""
    positions_checked: int = 0


class EmptyLibraryError(ValueError):
    """No tracks matched, so there is nothing to put in a playlist."""


class CoverageError(RuntimeError):
    """A coverage check failed before writing (a bug guard: it should never happen)."""


class IncompleteReadError(RuntimeError):
    """The track list read from Plex could not be confirmed complete and duplicate-free."""


READ_ATTEMPTS = 3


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
    """Read every matching track exactly once, or fail.

    The list is read page by page, so a library that changes during the read
    (Plex scanning, tracks added or removed) could shift the pages and skip or
    repeat tracks. To rule that out, Plex's count is taken before and after
    the read, and the read is accepted only when both counts equal the number
    of tracks read and no rating key appears twice. Otherwise it is retried, up
    to ``READ_ATTEMPTS`` times, and then fails rather than shuffle an
    incomplete list.
    """
    problem = ""
    for _ in range(READ_ATTEMPTS):
        report(Progress("loading", 0, None))
        expected = await client.count_tracks(library_key, filters)
        tracks: list[PlexTrack] = []
        seen: set[str] = set()
        repeated = 0
        async for track in client.iter_tracks(library_key, filters):
            if track.rating_key in seen:
                repeated += 1
            seen.add(track.rating_key)
            tracks.append(track)
            if len(tracks) % 1000 == 0:
                report(Progress("loading", len(tracks), expected))
        after = await client.count_tracks(library_key, filters)
        if repeated:
            problem = f"{repeated} tracks were listed twice"
        elif expected != after:
            problem = f"the track count changed from {expected:,} to {after:,} during the read"
        elif len(tracks) != expected:
            problem = f"Plex reported {expected:,} tracks but listed {len(tracks):,}"
        elif not tracks:
            raise EmptyLibraryError("No tracks match")
        else:
            return tracks
    raise IncompleteReadError(
        f"Couldn't read a complete track list from Plex after {READ_ATTEMPTS} tries: {problem}. "
        "If Plex is scanning your library, try again when the scan finishes."
    )


async def write_and_verify(
    client: PlaylistClient,
    *,
    machine_identifier: str,
    order: Sequence[str],
    title: str,
    target: PlexPlaylist | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    report: ProgressCallback,
    already_written: int = 0,
    on_playlist: Callable[[str], None] | None = None,
) -> ShuffledPlaylist:
    """Write ``order`` into a new playlist (or replace ``target``'s tracks), then check it.

    ``already_written`` (resuming only) says ``target`` already holds the first
    that many keys of ``order``, so only the rest is added. ``on_playlist`` is
    called with the playlist's key as soon as it exists, before any tracks
    beyond the first batch are written.
    """
    total = len(order)
    if target is None and already_written:
        raise ValueError("already_written needs a target playlist")
    report(Progress("creating", already_written, total))
    if target is None:
        chunks = batches(order, batch_size)
        playlist = await client.create_playlist(title, machine_identifier, chunks[0])
        if on_playlist:
            on_playlist(playlist.rating_key)
        try:
            await client.set_playlist_summary(playlist.rating_key, APP_MARKER)
        except PlexError:
            pass  # the playlist is fine; it just won't be offered for replacing later
        remaining = chunks[1:]
        added = len(chunks[0])
    else:
        playlist, added = target, already_written
        if on_playlist:
            on_playlist(playlist.rating_key)
        if not already_written:
            report(Progress("clearing", 0, total))
            await client.clear_playlist(target.rating_key)
        remaining = batches(order[already_written:], batch_size)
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
    return ShuffledPlaylist(
        playlist.rating_key, playlist.title, total, order=tuple(order),
        readback_sha256=fingerprint(stored), positions_checked=len(stored),
    )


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
    journal: Journal | None = None,
) -> ShuffledPlaylist:
    """Shuffle matching tracks into a new or replaced, verified Plex playlist.

    With a ``journal``, the intended order is saved before writing and removed
    after verification, so an interrupted write can be finished later.
    """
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
    eligible = [track.rating_key for track in tracks]
    report(Progress("shuffling", 0, len(tracks)))
    duplicates = 0
    if options.dedupe:
        # One random copy per song (or artist), then a fresh shuffle (see dedupe.py).
        shuffled, duplicates = shuffle_unique(tracks, options.dedupe, randbelow)
    else:
        shuffled = shuffle_tracks(tracks, randbelow=randbelow)
    del tracks
    candidates = [track.rating_key for track in shuffled]
    if options.limit is not None:
        del shuffled[options.limit :]  # the first N of a uniform shuffle is a uniform sample
    order = [track.rating_key for track in shuffled]
    labels = tuple((t.title or "", t.track_artist or t.artist or "") for t in shuffled)
    del shuffled
    cover = coverage(eligible, candidates, order, limit=options.limit, repeats_skipped=bool(options.dedupe))
    del eligible, candidates
    failed = [name for name, ok in cover["checks"].items() if ok is not True]
    if failed:
        raise CoverageError("Refusing to write: coverage check failed (" + ", ".join(failed) + ")")
    on_playlist = None
    if journal is not None:
        on_playlist = journal.begin(
            title, machine_identifier, order, target.rating_key if target else None, cover
        )
    written = await write_and_verify(
        client,
        machine_identifier=machine_identifier,
        order=order,
        title=title,
        target=target,
        batch_size=batch_size,
        report=report,
        on_playlist=on_playlist,
    )
    if journal is not None:
        journal.finish()
    return replace(written, duplicates_skipped=duplicates, labels=labels, cover=cover)
