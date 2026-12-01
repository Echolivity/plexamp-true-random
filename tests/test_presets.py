"""Tests for presets: saving settings and one-tap refresh."""
from __future__ import annotations

import random

import pytest
from fake_plex import FakePlexServer, FakeTrack

from plexamp_true_random.playlist import APP_MARKER, ReplaceRefusedError
from plexamp_true_random.plex.client import PlexClient
from plexamp_true_random.presets import PresetStore, new_preset, run_preset
from plexamp_true_random.spacing import count_violations


def library(n: int) -> list[FakeTrack]:
    return [FakeTrack(str(200_000 + i), artist=f"A{i % 8}", genres=("11",) if i % 3 == 0 else ("12",))
            for i in range(n)]


def client_for(server: FakePlexServer) -> PlexClient:
    return PlexClient("http://localhost:32400", "t", transport=server.transport())


ROCK = [("push", "1"), ("album.genre", "11"), ("pop", "1")]


async def rock():
    return ROCK


@pytest.fixture
def store(tmp_path):
    return PresetStore(tmp_path)


@pytest.mark.asyncio
async def test_first_run_creates_then_refreshes_replace_the_same_playlist(store):
    server = FakePlexServer(rich_tracks=library(300))
    preset = new_preset(title="Rock 25", machine_identifier="abc123", library_key="7",
                        filters={"match": "all", "rules": [{"field": "album.genre"}]}, limit=25,
                        spacing="artist", spacing_window=2, description="Album Genre is Rock · 25 tracks")
    store.save(preset)
    rock_keys = {t.key for t in server.rich_tracks if t.genres == ("11",)}
    artist = {t.key: t.artist for t in server.rich_tracks}
    async with client_for(server) as plex:
        _, made = await run_preset(plex, store, preset.id, filters=rock, randbelow=random.Random(1).randrange)
        before = list(server.playlists[made.playlist_key])
        _, again = await run_preset(plex, store, preset.id, filters=rock, randbelow=random.Random(2).randrange)
    assert again.playlist_key == made.playlist_key and len(server.playlists) == 1
    after = server.playlists[made.playlist_key]
    assert len(before) == len(after) == 25 and after != before
    assert set(after) <= rock_keys
    assert count_violations(after, artist.get, 2) <= 2
    assert server.playlist_meta[made.playlist_key]["summary"] == APP_MARKER
    saved = store.load(preset.id)
    assert saved.playlist_key == made.playlist_key and saved.last_track_count == 25 and saved.last_run_at


@pytest.mark.asyncio
async def test_deleted_playlist_is_recreated_and_foreign_one_refused(store):
    server = FakePlexServer(rich_tracks=library(50))
    preset = new_preset(title="All", machine_identifier="abc123", library_key="7", limit=10)
    store.save(preset)

    async def none():
        return []

    async with client_for(server) as plex:
        _, made = await run_preset(plex, store, preset.id, filters=none)
        del server.playlists[made.playlist_key]
        _, remade = await run_preset(plex, store, preset.id, filters=none)
        assert remade.playlist_key != made.playlist_key
        server.playlist_meta[remade.playlist_key]["summary"] = "mine now"
        with pytest.raises(ReplaceRefusedError, match="made by this app"):
            await run_preset(plex, store, preset.id, filters=none)
    assert server.playlists[remade.playlist_key]  # untouched by the refused run


def test_store_lists_by_title_and_rejects_bad_ids(store):
    for title in ("b side", "A side"):
        store.save(new_preset(title=title, machine_identifier="m", library_key="7"))
    assert [p.title for p in store.list()] == ["A side", "b side"]
    with pytest.raises(KeyError):
        store.load("../x")
