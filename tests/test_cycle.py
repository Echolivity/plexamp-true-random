"""Tests for rolling no-repeat cycles against a simulated Plex server."""
from __future__ import annotations

import random
from collections import Counter

import pytest
from fake_plex import FakePlexServer, FakeTrack

from plexamp_true_random.cycle import Cycle, CycleStore, advance_cycle, start_cycle
from plexamp_true_random.playlist import (
    APP_MARKER,
    PlaylistVerificationError,
    ReplaceRefusedError,
)
from plexamp_true_random.plex.client import PlexClient


def library(n: int) -> list[FakeTrack]:
    return [FakeTrack(str(100_000 + i), title=f"T{i}", genres=("11",) if i % 2 else ("12",)) for i in range(n)]


def client_for(server: FakePlexServer) -> PlexClient:
    return PlexClient("http://localhost:32400", "t", page_size=1000, transport=server.transport())


async def no_filters():
    return []


@pytest.fixture
def store(tmp_path):
    return CycleStore(tmp_path)


@pytest.mark.asyncio
async def test_a_cycle_plays_every_track_once_in_batches_then_reshuffles(store):
    server = FakePlexServer(rich_tracks=library(2_500))
    async with client_for(server) as plex:
        first = await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                  title="Rolling", chunk_size=1_000, randbelow=random.Random(1).randrange)
        key = first.playlist.playlist_key
        batches = [list(server.playlists[key])]
        assert server.playlist_meta[key]["summary"] == APP_MARKER
        for _ in range(2):
            result = await advance_cycle(plex, store, first.cycle.id, filters=no_filters)
            assert result.playlist.playlist_key == key  # always the same playlist
            batches.append(list(server.playlists[key]))
        assert [len(b) for b in batches] == [1_000, 1_000, 500]  # the last batch is shorter
        played = [k for b in batches for k in b]
        assert Counter(played) == Counter(t.key for t in server.rich_tracks)  # each exactly once
        saved = store.load(first.cycle.id)
        assert saved.finished and saved.number == 1 and saved.order[:1000] == batches[0]

        fourth = await advance_cycle(plex, store, first.cycle.id, filters=no_filters,
                                     randbelow=random.Random(2).randrange)
    assert fourth.cycle.number == 2 and fourth.cycle.position == 1_000
    assert server.playlists[key] == fourth.cycle.order[:1000]
    assert fourth.cycle.order != saved.order
    assert len(server.playlists) == 1


@pytest.mark.asyncio
async def test_deleted_tracks_are_skipped_and_the_batch_topped_up(store):
    server = FakePlexServer(rich_tracks=library(300))
    async with client_for(server) as plex:
        started = await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                    title="R", chunk_size=100)
        upcoming = started.cycle.order[100:200]
        gone = set(upcoming[::4])  # delete 25 of the next 100
        server.rich_tracks = [t for t in server.rich_tracks if t.key not in gone]
        result = await advance_cycle(plex, store, started.cycle.id, filters=no_filters)
    stored = server.playlists[result.playlist.playlist_key]
    assert result.skipped == 25 and len(stored) == 100
    assert not gone & set(stored)
    expected = [k for k in started.cycle.order[100:] if k not in gone][:100]
    assert stored == expected
    assert result.cycle.position == 225


@pytest.mark.asyncio
async def test_filters_apply_to_the_cycle_and_to_each_reshuffle(store):
    server = FakePlexServer(rich_tracks=library(60))
    rock = [("push", "1"), ("album.genre", "11"), ("pop", "1")]

    async def rock_filters():
        return rock

    async with client_for(server) as plex:
        started = await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                    title="Rock", chunk_size=30, filters=rock,
                                    filters_tree={"match": "all", "rules": [{"field": "album.genre"}]})
        nxt = await advance_cycle(plex, store, started.cycle.id, filters=rock_filters)
    rock_keys = {t.key for t in server.rich_tracks if t.genres == ("11",)}
    assert set(started.cycle.order) == rock_keys and nxt.cycle.number == 2
    assert set(server.playlists[nxt.playlist.playlist_key]) <= rock_keys
    assert started.cycle.public()["filtered"] is True


@pytest.mark.asyncio
async def test_position_only_moves_after_a_verified_write(store):
    server = FakePlexServer(rich_tracks=library(200))
    async with client_for(server) as plex:
        started = await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                    title="R", chunk_size=50)
        server.reorder_on_read = True
        with pytest.raises(PlaylistVerificationError):
            await advance_cycle(plex, store, started.cycle.id, filters=no_filters)
        assert store.load(started.cycle.id).position == 50  # unchanged: retry the same batch
        server.reorder_on_read = False
        retried = await advance_cycle(plex, store, started.cycle.id, filters=no_filters)
    assert retried.cycle.position == 100
    assert server.playlists[retried.playlist.playlist_key] == started.cycle.order[50:100]


@pytest.mark.asyncio
async def test_a_deleted_playlist_is_recreated_but_a_foreign_one_is_refused(store):
    server = FakePlexServer(rich_tracks=library(100))
    async with client_for(server) as plex:
        started = await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                    title="R", chunk_size=20)
        del server.playlists[started.playlist.playlist_key]
        recreated = await advance_cycle(plex, store, started.cycle.id, filters=no_filters)
        assert recreated.playlist.playlist_key != started.playlist.playlist_key
        server.playlist_meta[recreated.playlist.playlist_key]["summary"] = "edited by hand"
        with pytest.raises(ReplaceRefusedError, match="made by this app"):
            await advance_cycle(plex, store, started.cycle.id, filters=no_filters)


def test_store_round_trip_listing_and_ids(store):
    one = Cycle(id="0000aaaa", machine_identifier="m", library_key="7", title="A", chunk_size=10,
                order=["1", "2"], updated_at="2026-12-01T10:00:00+00:00")
    two = Cycle(id="0000bbbb", machine_identifier="m", library_key="7", title="B", chunk_size=10,
                updated_at="2026-12-01T11:00:00+00:00")
    store.save(one)
    store.save(two)
    assert store.load("0000aaaa") == one
    assert [c.id for c in store.list()] == ["0000bbbb", "0000aaaa"]
    store.delete("0000aaaa")
    assert [c.id for c in store.list()] == ["0000bbbb"]
    for bad in ("../../etc", "0000AAAA", "nope"):
        with pytest.raises(KeyError):
            store.load(bad)
    assert not list(store.root.glob("cycles/*.tmp"))


@pytest.mark.asyncio
async def test_cycle_size_is_bounded(store):
    async with client_for(FakePlexServer(rich_tracks=library(5))) as plex:
        for size in (0, 50_001):
            with pytest.raises(ValueError):
                await start_cycle(plex, store, machine_identifier="abc123", library_key="7",
                                  title="R", chunk_size=size)


@pytest.mark.asyncio
async def test_existence_check_handles_missing_batches():
    server = FakePlexServer(rich_tracks=library(3))
    async with client_for(server) as plex:
        assert await plex.existing_rating_keys(["100000", "999999", "100002"]) == {"100000", "100002"}
        assert await plex.existing_rating_keys(["999998", "999999"]) == set()
        with pytest.raises(ValueError):
            await plex.existing_rating_keys(["1,2"])
