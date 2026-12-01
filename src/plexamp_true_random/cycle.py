"""Rolling no-repeat cycles.

A cycle shuffles every matching track once, keeps that order on this PC, and
fills one Plex playlist with the next batch of it on each refresh. Over a full
cycle every track appears exactly once before any track repeats; then a new
cycle is shuffled from the library as it is at that point.

Why: a whole-library playlist of hundreds of thousands of tracks takes hours
for Plex to build, while a batch of a thousand takes seconds, and the
no-repeat promise still covers the entire library.

Details:

* The order holds only Plex rating keys and lives in a JSON file under the
  app's data folder (no secrets). One file per cycle, written atomically.
* Before each batch is written, its tracks are checked against the server;
  tracks deleted since the cycle began are skipped and the batch is topped
  up from further along the order. Tracks added since then join the next
  cycle.
* The cycle's position only moves on after the playlist has been written and
  verified, so a failed refresh can simply be retried.
* If the cycle's playlist was deleted in Plex, the next refresh makes a new
  one. If it is no longer one this app made (summary changed) or has become a
  smart playlist, the refresh is refused.
* The final batch of a cycle may be shorter than the batch size.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .playlist import (
    PlaylistClient,
    Progress,
    ProgressCallback,
    ReplaceRefusedError,
    ShuffledPlaylist,
    find_replaceable,
    load_tracks,
    write_and_verify,
)
from .randomizer import RandBelow, shuffle_tracks

MAX_CYCLE_SIZE = 50_000
_CYCLE_ID = re.compile(r"[0-9a-f]{8}")

FiltersFactory = Callable[[], Awaitable[Sequence[tuple[str, str]]]]


def default_data_dir() -> Path:
    """%APPDATA%\\PlexampTrueRandom on Windows; PTR_DATA_DIR overrides it."""
    override = os.environ.get("PTR_DATA_DIR")
    if override:
        return Path(override)
    base = os.environ.get("APPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "PlexampTrueRandom"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Cycle:
    id: str
    machine_identifier: str
    library_key: str
    title: str
    chunk_size: int
    filters: dict[str, Any] | None = None
    playlist_key: str | None = None
    order: list[str] = field(default_factory=list)
    position: int = 0
    number: int = 1
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    @property
    def finished(self) -> bool:
        return self.position >= len(self.order)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "machine_identifier": self.machine_identifier,
            "library_key": self.library_key,
            "playlist_key": self.playlist_key,
            "chunk_size": self.chunk_size,
            "position": self.position,
            "total": len(self.order),
            "number": self.number,
            "filtered": bool(self.filters and self.filters.get("rules")),
            "updated_at": self.updated_at,
        }


class CycleStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, cycle_id: str) -> Path:
        if not _CYCLE_ID.fullmatch(cycle_id):
            raise KeyError(cycle_id)
        return self.root / "cycles" / f"{cycle_id}.json"

    def save(self, cycle: Cycle) -> None:
        path = self._path(cycle.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(cycle), separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)  # never leave a half-written cycle behind

    def load(self, cycle_id: str) -> Cycle:
        try:
            data = json.loads(self._path(cycle_id).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise KeyError(cycle_id) from exc
        return Cycle(**data)

    def list(self) -> list[Cycle]:
        folder = self.root / "cycles"
        if not folder.is_dir():
            return []
        cycles = [self.load(p.stem) for p in folder.glob("*.json") if _CYCLE_ID.fullmatch(p.stem)]
        return sorted(cycles, key=lambda c: c.updated_at, reverse=True)

    def delete(self, cycle_id: str) -> None:
        try:
            self._path(cycle_id).unlink()
        except FileNotFoundError as exc:
            raise KeyError(cycle_id) from exc


@dataclass(frozen=True)
class CycleResult:
    cycle: Cycle
    playlist: ShuffledPlaylist
    skipped: int


async def _shuffled_order(
    client: PlaylistClient,
    library_key: str,
    filters: Sequence[tuple[str, str]],
    randbelow: RandBelow | None,
    report: ProgressCallback,
) -> list[str]:
    tracks = await load_tracks(client, library_key, filters, report)
    report(Progress("shuffling", 0, len(tracks)))
    return [t.rating_key for t in shuffle_tracks(tracks, randbelow=randbelow)]


async def _next_batch(
    client: PlaylistClient, cycle: Cycle, report: ProgressCallback
) -> tuple[list[str], int, int]:
    """The next ``chunk_size`` tracks that still exist, the new position, and how many were skipped."""
    batch: list[str] = []
    position, skipped = cycle.position, 0
    while len(batch) < cycle.chunk_size and position < len(cycle.order):
        wanted = cycle.order[position : position + cycle.chunk_size - len(batch)]
        report(Progress("checking", len(batch), cycle.chunk_size))
        existing = await client.existing_rating_keys(wanted)
        for key in wanted:
            if key in existing:
                batch.append(key)
            else:
                skipped += 1
        position += len(wanted)
    return batch, position, skipped


async def _write_next(
    client: PlaylistClient,
    store: CycleStore,
    cycle: Cycle,
    new_order: Callable[[], Awaitable[list[str]]],
    report: ProgressCallback,
) -> CycleResult:
    batch, position, skipped = await _next_batch(client, cycle, report)
    if not batch:
        # Everything left in this cycle has been deleted: start the next cycle.
        cycle.order, cycle.position, cycle.number = await new_order(), 0, cycle.number + 1
        store.save(cycle)
        batch, position, more = await _next_batch(client, cycle, report)
        skipped += more
        if not batch:
            raise ReplaceRefusedError("None of the tracks in this cycle exist any more")

    target = None
    if cycle.playlist_key:
        try:
            target = find_replaceable(await client.list_audio_playlists(), cycle.playlist_key)
        except ReplaceRefusedError as exc:
            if "no longer exists" not in str(exc):
                raise
            target = None  # deleted in Plex: make a new playlist for this cycle
    result = await write_and_verify(
        client,
        machine_identifier=cycle.machine_identifier,
        order=batch,
        title=cycle.title,
        target=target,
        report=report,
    )
    # Only now, with the batch written and verified, does the cycle move on.
    cycle.playlist_key, cycle.position, cycle.updated_at = result.playlist_key, position, _now()
    store.save(cycle)
    return CycleResult(cycle, result, skipped)


async def start_cycle(
    client: PlaylistClient,
    store: CycleStore,
    *,
    machine_identifier: str,
    library_key: str,
    title: str,
    chunk_size: int,
    filters: Sequence[tuple[str, str]] = (),
    filters_tree: dict[str, Any] | None = None,
    randbelow: RandBelow | None = None,
    on_progress: ProgressCallback | None = None,
) -> CycleResult:
    """Shuffle every matching track once, save the order, and write the first batch."""
    if not 1 <= chunk_size <= MAX_CYCLE_SIZE:
        raise ValueError(f"A cycle batch must be between 1 and {MAX_CYCLE_SIZE:,} tracks")
    report = on_progress or (lambda _: None)
    order = await _shuffled_order(client, library_key, filters, randbelow, report)
    cycle = Cycle(
        id=secrets.token_hex(4),
        machine_identifier=machine_identifier,
        library_key=library_key,
        title=title,
        chunk_size=chunk_size,
        filters=filters_tree,
        order=order,
    )
    store.save(cycle)  # the order survives even if writing the first batch fails

    async def reshuffle() -> list[str]:
        return await _shuffled_order(client, library_key, filters, randbelow, report)

    return await _write_next(client, store, cycle, reshuffle, report)


async def advance_cycle(
    client: PlaylistClient,
    store: CycleStore,
    cycle_id: str,
    *,
    filters: FiltersFactory,
    randbelow: RandBelow | None = None,
    on_progress: ProgressCallback | None = None,
) -> CycleResult:
    """Write the cycle's next batch, starting a freshly shuffled cycle when one ends."""
    report = on_progress or (lambda _: None)
    cycle = store.load(cycle_id)

    async def reshuffle() -> list[str]:
        return await _shuffled_order(client, cycle.library_key, await filters(), randbelow, report)

    if cycle.finished:
        cycle.order, cycle.position, cycle.number = await reshuffle(), 0, cycle.number + 1
        store.save(cycle)
    return await _write_next(client, store, cycle, reshuffle, report)
