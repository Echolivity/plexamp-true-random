"""Unfinished playlist writes, kept on disk so they can be finished later.

Writing a big playlist takes many requests. If the app is stopped, closed or
loses its connection part-way, the playlist in Plex is left partly written,
and when replacing, the old tracks are already gone. So before the first
request, the intended order is saved here. The record is removed only after
the playlist has been written and verified.

``resume_write`` finishes an unfinished write. It reads the playlist back from
Plex: if Plex holds the start of the intended order, only the rest is added;
if it holds anything else, its tracks are replaced. Either way the result is
verified exactly like a normal write. Records hold rating keys and titles, no
secrets.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .playlist import (
    PlaylistClient,
    ProgressCallback,
    ReplaceRefusedError,
    ShuffledPlaylist,
    find_replaceable,
    write_and_verify,
)
from .storage import JsonRecords, new_id, now


@dataclass
class PendingWrite:
    id: str
    title: str
    machine_identifier: str
    order: list[str]
    playlist_key: str | None = None
    replacing: bool = False
    preset_id: str | None = None
    created_at: str = field(default_factory=now)
    cover: dict[str, Any] | None = None  # coverage checks from the original shuffle
    selection: dict[str, Any] | None = None  # library, filters, repeats, sample size

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "title": self.title, "machine_identifier": self.machine_identifier,
            "track_count": len(self.order), "playlist_key": self.playlist_key,
            "replacing": self.replacing, "preset_id": self.preset_id, "created_at": self.created_at,
        }


class WriteStore:
    def __init__(self, root: Path) -> None:
        self._records = JsonRecords(root, "unfinished")

    def begin(self, *, title: str, machine_identifier: str, order: list[str],
              playlist_key: str | None, preset_id: str | None = None,
              cover: dict[str, Any] | None = None, selection: dict[str, Any] | None = None) -> PendingWrite:
        pending = PendingWrite(new_id(), title, machine_identifier, list(order), playlist_key,
                               replacing=playlist_key is not None, preset_id=preset_id,
                               cover=cover, selection=selection)
        self.save(pending)
        return pending

    def save(self, pending: PendingWrite) -> None:
        self._records.write(pending.id, asdict(pending))

    def load(self, write_id: str) -> PendingWrite:
        return PendingWrite(**self._records.read(write_id))

    def list(self) -> list[PendingWrite]:
        return sorted((self.load(i) for i in self._records.ids()), key=lambda p: p.created_at)

    def finish(self, write_id: str) -> None:
        self._records.delete(write_id)


class WriteJournal:
    """Journal for one ``create_shuffled_playlist`` call (see ``playlist.Journal``)."""

    def __init__(self, store: WriteStore, preset_id: str | None = None,
                 selection: dict[str, Any] | None = None) -> None:
        self.store, self.preset_id, self.selection = store, preset_id, selection
        self.pending: PendingWrite | None = None

    def begin(self, title: str, machine_identifier: str, order: list[str],
              playlist_key: str | None, cover: dict[str, Any] | None = None) -> Callable[[str], None]:
        pending = self.pending = self.store.begin(
            title=title, machine_identifier=machine_identifier, order=order,
            playlist_key=playlist_key, preset_id=self.preset_id, cover=cover, selection=self.selection,
        )

        def remember(key: str) -> None:
            if pending.playlist_key != key:
                pending.playlist_key = key
                self.store.save(pending)

        return remember

    def finish(self) -> None:
        if self.pending is not None:
            self.store.finish(self.pending.id)


async def resume_write(
    client: PlaylistClient, store: WriteStore, write_id: str, *, on_progress: ProgressCallback | None = None
) -> tuple[PendingWrite, ShuffledPlaylist]:
    """Finish an unfinished write, then verify it. The record is removed only on success."""
    pending = store.load(write_id)
    report = on_progress or (lambda _: None)
    target = None
    already = 0
    if pending.playlist_key:
        try:
            target = find_replaceable(await client.list_audio_playlists(), pending.playlist_key)
        except ReplaceRefusedError as exc:
            if "no longer exists" not in str(exc):
                raise
            target = None  # deleted in Plex since: write a new playlist
    if target is not None:
        stored = [key async for key in client.iter_playlist_item_keys(target.rating_key)]
        if stored == pending.order[: len(stored)]:
            already = len(stored)

    def remember(playlist_key: str) -> None:
        if pending.playlist_key != playlist_key:
            pending.playlist_key = playlist_key
            store.save(pending)

    result = await write_and_verify(
        client, machine_identifier=pending.machine_identifier, order=pending.order,
        title=pending.title, target=target, already_written=already, report=report,
        on_playlist=remember,
    )
    store.finish(pending.id)
    return pending, result

