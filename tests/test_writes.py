"""Complete reads and resumable writes: edge cases and interruptions."""
from __future__ import annotations

import random

import pytest
from fake_plex import FakePlexServer, FakeTrack

from plexamp_true_random.playlist import (
    APP_MARKER,
    READ_ATTEMPTS,
    EmptyLibraryError,
    IncompleteReadError,
    PlaylistOptions,
    ReplaceRefusedError,
    create_shuffled_playlist,
    load_tracks,
)
from plexamp_true_random.plex.client import PlexClient, PlexError, PlexProtocolError
from plexamp_true_random.writes import WriteJournal, WriteStore, resume_write


def library(n: int, first: int = 10_000) -> list[FakeTrack]:
    return [FakeTrack(str(first + i), title=f"T{i}", artist=f"A{i % 7}") for i in range(n)]


def client_for(server: FakePlexServer) -> PlexClient:
    return PlexClient("http://localhost:32400", "t", transport=server.transport(), page_size=100)


def no_progress(_):
    pass


# --- reading every track exactly once ------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 99, 100, 101, 250])
async def test_page_boundaries_and_single_track_libraries(size):
    server = FakePlexServer(rich_tracks=library(size))
    async with client_for(server) as plex:
        tracks = await load_tracks(plex, "7", (), no_progress)
    assert [t.rating_key for t in tracks] == [t.key for t in server.rich_tracks]


@pytest.mark.asyncio
async def test_empty_library_is_reported_as_empty():
    async with client_for(FakePlexServer(rich_tracks=[])) as plex:
        with pytest.raises(EmptyLibraryError):
            await load_tracks(plex, "7", (), no_progress)


@pytest.mark.asyncio
async def test_a_track_added_mid_read_is_caught_and_the_read_retried():
    """A new track sorted to the front shifts the pages: without the check, one track is listed twice."""
    server = FakePlexServer(rich_tracks=library(250))
    reads = {"n": 0}

    def scanner(start: int) -> None:
        if start == 100 and reads["n"] == 0:
            reads["n"] += 1
            server.rich_tracks.insert(0, FakeTrack("99999", title="New", artist="A0"))

    server.on_library_page = scanner
    async with client_for(server) as plex:
        tracks = await load_tracks(plex, "7", (), no_progress)
    keys = [t.rating_key for t in tracks]
    assert len(keys) == len(set(keys)) == 251 and set(keys) == {t.key for t in server.rich_tracks}


@pytest.mark.asyncio
async def test_a_library_that_keeps_changing_fails_instead_of_shuffling_a_partial_list():
    server = FakePlexServer(rich_tracks=library(250))
    added = iter(range(50_000, 60_000))

    def scanner(start: int) -> None:
        if start == 100:
            server.rich_tracks.insert(0, FakeTrack(str(next(added)), title="New", artist="A0"))

    server.on_library_page = scanner
    async with client_for(server) as plex:
        with pytest.raises(IncompleteReadError, match=f"after {READ_ATTEMPTS} tries"):
            await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7", title="X")
    assert server.playlists == {}  # nothing written


@pytest.mark.asyncio
async def test_duplicate_rating_keys_from_plex_are_never_shuffled_in():
    tracks = library(150)
    tracks[120] = FakeTrack(tracks[3].key, title="Dup", artist="A0")
    async with client_for(FakePlexServer(rich_tracks=tracks)) as plex:
        with pytest.raises(IncompleteReadError, match="listed twice"):
            await load_tracks(plex, "7", (), no_progress)


@pytest.mark.asyncio
async def test_a_track_without_a_rating_key_is_an_error_not_a_silent_omission():
    server = FakePlexServer(rich_tracks=library(5))
    server.rich_tracks[2] = FakeTrack("", title="Broken", artist="A0")
    async with client_for(server) as plex:
        with pytest.raises(PlexProtocolError):
            await load_tracks(plex, "7", (), no_progress)


# --- interrupted writes and resuming ---------------------------------------------

async def interrupted(server, store, *, after_puts, **kwargs):
    server.fail_put_after = after_puts
    async with client_for(server) as plex:
        with pytest.raises(PlexError):
            await create_shuffled_playlist(
                plex, machine_identifier="abc123", library_key="7", title="Big",
                batch_size=100, journal=WriteJournal(store), randbelow=random.Random(5).randrange, **kwargs,
            )
    server.fail_put_after = None
    [pending] = store.list()
    return pending


@pytest.mark.asyncio
async def test_interrupted_new_playlist_is_resumed_from_where_it_stopped(tmp_path):
    server, store = FakePlexServer(rich_tracks=library(1000)), WriteStore(tmp_path)
    pending = await interrupted(server, store, after_puts=3)
    assert server.playlists[pending.playlist_key] == pending.order[:400]  # create + 3 batches
    deletes_before = sum(r.method == "DELETE" for r in server.requests)
    async with client_for(server) as plex:
        _, result = await resume_write(plex, store, pending.id)
    assert server.playlists[result.playlist_key] == pending.order
    assert sorted(pending.order) == sorted(t.key for t in server.rich_tracks)
    assert sum(r.method == "DELETE" for r in server.requests) == deletes_before  # only the rest was added
    assert store.list() == []


@pytest.mark.asyncio
async def test_interrupted_replace_keeps_its_intended_order_and_finishes(tmp_path):
    server, store = FakePlexServer(rich_tracks=library(600)), WriteStore(tmp_path)
    server.playlists["500"] = ["1", "2"]
    server.playlist_meta["500"] = {"title": "Daily", "summary": APP_MARKER}
    pending = await interrupted(server, store, after_puts=2,
                                options=PlaylistOptions(replace_playlist_key="500"))
    assert pending.replacing and pending.playlist_key == "500"
    assert server.playlists["500"] == pending.order[:200]  # old tracks gone, new order half written
    async with client_for(server) as plex:
        await resume_write(plex, store, pending.id)
    assert server.playlists["500"] == pending.order and store.list() == []


@pytest.mark.asyncio
async def test_a_playlist_changed_since_is_rewritten_and_a_deleted_one_recreated(tmp_path):
    server, store = FakePlexServer(rich_tracks=library(300)), WriteStore(tmp_path)
    pending = await interrupted(server, store, after_puts=1)
    server.playlists[pending.playlist_key].reverse()  # someone reordered it in Plex
    async with client_for(server) as plex:
        await resume_write(plex, store, pending.id)
    assert server.playlists[pending.playlist_key] == pending.order

    again = await interrupted(server, store, after_puts=0)
    del server.playlists[again.playlist_key]
    async with client_for(server) as plex:
        _, result = await resume_write(plex, store, again.id)
    assert result.playlist_key != again.playlist_key and server.playlists[result.playlist_key] == again.order


@pytest.mark.asyncio
async def test_resume_refuses_a_playlist_no_longer_marked_as_ours(tmp_path):
    server, store = FakePlexServer(rich_tracks=library(300)), WriteStore(tmp_path)
    pending = await interrupted(server, store, after_puts=1)
    server.playlist_meta[pending.playlist_key]["summary"] = "mine now"
    before = list(server.playlists[pending.playlist_key])
    async with client_for(server) as plex:
        with pytest.raises(ReplaceRefusedError):
            await resume_write(plex, store, pending.id)
    assert server.playlists[pending.playlist_key] == before and len(store.list()) == 1


@pytest.mark.asyncio
async def test_a_successful_write_leaves_no_record(tmp_path):
    server, store = FakePlexServer(rich_tracks=library(300)), WriteStore(tmp_path)
    async with client_for(server) as plex:
        await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7", title="Ok",
                                       journal=WriteJournal(store))
    assert store.list() == []
