"""Presets: saved playlist settings that can be refreshed with one tap.

A preset remembers a library, its filters, how many tracks and duplicate handling, plus
the playlist it fills. Refreshing it shuffles again with the same settings and
replaces that playlist's tracks, so Plex keeps it as the same playlist.

* If the playlist was deleted in Plex, the refresh makes a new one.
* If it is no longer marked as made by this app, or has become a smart
  playlist, the refresh is refused.
* Presets are stored as JSON next to cycles (no secrets). The filters are
  kept as the rule tree and compiled against the server's schema at each run,
  so a field the server stops offering fails clearly instead of silently.
* ``description`` is a plain-English summary written by the page when the
  preset is saved; it is for display only.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .dedupe import DedupeMode
from .playlist import (
    Journal,
    PlaylistClient,
    PlaylistOptions,
    ProgressCallback,
    ReplaceRefusedError,
    ShuffledPlaylist,
    create_shuffled_playlist,
    find_replaceable,
)
from .randomizer import RandBelow
from .storage import JsonRecords, new_id, now

FiltersFactory = Callable[[], Awaitable[Sequence[tuple[str, str]]]]


@dataclass
class Preset:
    id: str
    title: str
    machine_identifier: str
    library_key: str
    filters: dict[str, Any] | None = None
    limit: int | None = None
    dedupe: DedupeMode | None = None
    description: str = ""
    playlist_key: str | None = None
    last_run_at: str | None = None
    last_track_count: int | None = None
    created_at: str = field(default_factory=now)

    def options(self, filters: Sequence[tuple[str, str]], replace_key: str | None) -> PlaylistOptions:
        return PlaylistOptions(
            filters=filters,
            limit=self.limit,
            replace_playlist_key=replace_key,
            dedupe=self.dedupe,
        )

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "machine_identifier": self.machine_identifier,
            "library_key": self.library_key,
            "description": self.description,
            "playlist_key": self.playlist_key,
            "limit": self.limit,
            "dedupe": self.dedupe,
            "last_run_at": self.last_run_at,
            "last_track_count": self.last_track_count,
        }


class PresetStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._records = JsonRecords(root, "presets")

    def save(self, preset: Preset) -> None:
        self._records.write(preset.id, asdict(preset))

    def load(self, preset_id: str) -> Preset:
        return _from_record(self._records.read(preset_id))

    def list(self) -> list[Preset]:
        presets = [self.load(i) for i in self._records.ids()]
        return sorted(presets, key=lambda p: p.title.casefold())

    def delete(self, preset_id: str) -> None:
        self._records.delete(preset_id)


def _from_record(data: dict[str, Any]) -> Preset:
    """Build a preset, ignoring the spacing settings older versions saved."""
    spaced = data.pop("spacing", None)
    data.pop("spacing_window", None)
    if spaced:
        parts = data.get("description", "").split(" · ")
        data["description"] = " · ".join(p for p in parts if " spacing " not in p)
    return Preset(**data)


def new_preset(**fields: Any) -> Preset:
    return Preset(id=new_id(), **fields)


def record_run(store: PresetStore, preset: Preset, result: ShuffledPlaylist) -> Preset:
    preset.playlist_key = result.playlist_key
    preset.last_run_at = now()
    preset.last_track_count = result.track_count
    store.save(preset)
    return preset


async def run_preset(
    client: PlaylistClient,
    store: PresetStore,
    preset_id: str,
    *,
    filters: FiltersFactory,
    randbelow: RandBelow | None = None,
    on_progress: ProgressCallback | None = None,
    journal: Journal | None = None,
) -> tuple[Preset, ShuffledPlaylist]:
    """Shuffle again with the preset's settings into its own playlist."""
    preset = store.load(preset_id)
    replace_key = None
    if preset.playlist_key:
        try:
            find_replaceable(await client.list_audio_playlists(), preset.playlist_key)
            replace_key = preset.playlist_key
        except ReplaceRefusedError as exc:
            if "no longer exists" not in str(exc):
                raise
            # deleted in Plex: make a new playlist for this preset
    result = await create_shuffled_playlist(
        client,
        machine_identifier=preset.machine_identifier,
        library_key=preset.library_key,
        title=preset.title,
        options=preset.options(await filters(), replace_key),
        randbelow=randbelow,
        on_progress=on_progress,
        journal=journal,
    )
    return record_run(store, preset, result), result
