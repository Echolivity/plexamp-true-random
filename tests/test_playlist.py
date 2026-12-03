"""Tests for playlist creation against a simulated Plex server."""
from __future__ import annotations

import random
import time

import pytest
from fake_plex import FakePlexServer

from plexamp_true_random.playlist import (
    EmptyLibraryError,
    PlaylistVerificationError,
    Progress,
    batches,
    create_shuffled_playlist,
    describe_mismatch,
)
from plexamp_true_random.plex.client import PlexClient, PlexPlaylist
from plexamp_true_random.randomizer import fisher_yates


def library(n: int, start: int = 100_000) -> list[tuple[str, str]]:
    return [(str(start + i), f"Track {i}") for i in range(n)]


def client_for(server: FakePlexServer, page_size: int = 1000) -> PlexClient:
    return PlexClient(
        "http://localhost:32400", "test-token", page_size=page_size, transport=server.transport()
    )


# --- PlexClient playlist calls ----------------------------------------------


@pytest.mark.asyncio
async def test_create_playlist_sends_ordered_uri():
    server = FakePlexServer()
    async with client_for(server) as plex:
        playlist = await plex.create_playlist("  Mix  ", "abc123", ["30", "10", "20"])
    assert playlist == PlexPlaylist(rating_key="9000", title="Mix", leaf_count=3)
    assert server.playlists["9000"] == ["30", "10", "20"]
    request = server.requests[0]
    assert request.method == "POST"
    assert "test-token" not in str(request.url)


@pytest.mark.asyncio
async def test_add_and_read_back_playlist_items_with_pagination():
    server = FakePlexServer()
    async with client_for(server, page_size=2) as plex:
        playlist = await plex.create_playlist("Mix", "abc123", ["1"])
        await plex.add_to_playlist(playlist.rating_key, "abc123", ["2", "3"])
        await plex.add_to_playlist(playlist.rating_key, "abc123", ["4", "5"])
        keys = [k async for k in plex.iter_playlist_item_keys(playlist.rating_key)]
    assert keys == ["1", "2", "3", "4", "5"]
    assert server.count("GET", "/playlists/9000/items") == 3


@pytest.mark.parametrize(
    ("machine", "keys"),
    [("abc123", ["12a"]), ("abc123", ["1,2"]), ("abc/123", ["1"]), ("abc123", [])],
)
@pytest.mark.asyncio
async def test_invalid_identifiers_are_rejected_before_any_request(machine, keys):
    server = FakePlexServer()
    async with client_for(server) as plex:
        with pytest.raises(ValueError):
            await plex.create_playlist("Mix", machine, keys)
        with pytest.raises(ValueError):
            await plex.add_to_playlist("9../x", "abc123", ["1"])
    assert server.requests == []


@pytest.mark.asyncio
async def test_blank_title_is_rejected():
    async with client_for(FakePlexServer()) as plex:
        with pytest.raises(ValueError):
            await plex.create_playlist("   ", "abc123", ["1"])


@pytest.mark.asyncio
async def test_tracks_without_a_title_are_kept():
    server = FakePlexServer(tracks=[("1", "One"), ("2", ""), ("3", "Three")])
    async with client_for(server) as plex:
        tracks = [t async for t in plex.iter_tracks("7")]
    assert [t.rating_key for t in tracks] == ["1", "2", "3"]
    assert tracks[1].title == ""


# --- create_shuffled_playlist -----------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_playlist_matches_the_shuffle_exactly():
    server = FakePlexServer(tracks=library(1_050))
    seen: list[Progress] = []
    async with client_for(server, page_size=500) as plex:
        result = await create_shuffled_playlist(
            plex,
            machine_identifier="abc123",
            library_key="7",
            title="True Random",
            batch_size=200,
            randbelow=random.Random(42).randrange,
            on_progress=seen.append,
        )

    keys = [k for k, _ in server.tracks]
    expected = fisher_yates(keys, random.Random(42).randrange)
    assert server.playlists[result.playlist_key] == expected
    assert result.track_count == 1_050
    assert expected != keys
    assert server.count("POST", "/playlists") == 1
    assert server.count("PUT", "/playlists/9000/items") == 5  # 1,050 keys in batches of 200
    assert seen[0].stage == "loading"
    assert seen[-1] == Progress("verifying", 1_050, 1_050)
    created = [p.done for p in seen if p.stage == "creating"]
    assert created == [0, 200, 400, 600, 800, 1000, 1050]


@pytest.mark.asyncio
async def test_single_track_library():
    server = FakePlexServer(tracks=[("5", "Only")])
    async with client_for(server) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="One"
        )
    assert server.playlists[result.playlist_key] == ["5"]
    assert server.count("PUT", "/playlists/9000/items") == 0


@pytest.mark.asyncio
async def test_empty_library_creates_nothing():
    server = FakePlexServer(tracks=[])
    async with client_for(server) as plex:
        with pytest.raises(EmptyLibraryError):
            await create_shuffled_playlist(
                plex, machine_identifier="abc123", library_key="7", title="Mix"
            )
    assert server.count("POST", "/playlists") == 0


@pytest.mark.parametrize("fault", ["reorder_on_read", "drop_on_read"])
@pytest.mark.asyncio
async def test_wrong_stored_order_is_reported_with_the_playlist_key(fault):
    server = FakePlexServer(tracks=library(50))
    setattr(server, fault, True if fault == "reorder_on_read" else 3)
    async with client_for(server) as plex:
        with pytest.raises(PlaylistVerificationError) as error:
            await create_shuffled_playlist(
                plex, machine_identifier="abc123", library_key="7", title="Mix"
            )
    assert error.value.playlist_key == "9000"
    # Nothing is deleted automatically; the user decides what to do with it.
    assert server.count("DELETE", "/") == 0


@pytest.mark.asyncio
async def test_large_library_of_250k_tracks():
    size = 250_000
    server = FakePlexServer(tracks=library(size))
    started = time.perf_counter()
    async with client_for(server, page_size=10_000) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="Everything"
        )
    elapsed = time.perf_counter() - started
    print(f"\n250k-track playlist against fake server: {elapsed:.2f}s, "
          f"{len(server.requests)} requests")

    stored = server.playlists[result.playlist_key]
    assert len(stored) == size
    assert sorted(stored) == sorted(k for k, _ in server.tracks)
    longest_url = max(len(str(r.url)) for r in server.requests)
    assert longest_url < 4096, longest_url


# --- helpers -----------------------------------------------------------------


def test_batches_and_mismatch_descriptions():
    assert batches(["a", "b", "c"], 2) == [["a", "b"], ["c"]]
    with pytest.raises(ValueError):
        batches(["a"], 0)
    assert describe_mismatch(["1", "2"], ["1", "2"]) is None
    assert describe_mismatch(["1", "2"], ["2", "1"]) == "position 1 holds track 2, expected 1"
    assert describe_mismatch(["1", "2"], ["1"]) == "playlist has 1 tracks, expected 2"


# --- options: filters, size, one per artist, replace ------------------------------

from fake_plex import FakeTrack

from plexamp_true_random.playlist import (
    APP_MARKER,
    PlaylistOptions,
    ReplaceRefusedError,
)


@pytest.mark.asyncio
async def test_limit_keeps_a_random_sample_of_n():
    server = FakePlexServer(tracks=library(500))
    async with client_for(server) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="Sample",
            options=PlaylistOptions(limit=40), randbelow=random.Random(5).randrange,
        )
    stored = server.playlists[result.playlist_key]
    assert result.track_count == 40
    assert stored == fisher_yates([k for k, _ in server.tracks], random.Random(5).randrange)[:40]


@pytest.mark.asyncio
async def test_limit_larger_than_library_uses_everything():
    server = FakePlexServer(tracks=library(30))
    async with client_for(server) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="All",
            options=PlaylistOptions(limit=1000),
        )
    assert result.track_count == 30


@pytest.mark.asyncio
async def test_filters_are_applied_before_shuffling():
    tracks = [FakeTrack(str(100 + i), genres=("11",) if i % 3 == 0 else ("12",)) for i in range(90)]
    server = FakePlexServer(rich_tracks=tracks)
    async with client_for(server) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="Rock",
            options=PlaylistOptions(filters=[("push", "1"), ("album.genre", "11"), ("pop", "1")]),
        )
    stored = server.playlists[result.playlist_key]
    assert sorted(stored) == sorted(t.key for t in tracks if t.genres == ("11",))


@pytest.mark.asyncio
async def test_no_matching_tracks_creates_nothing():
    server = FakePlexServer(rich_tracks=[FakeTrack("1", genres=("12",))])
    async with client_for(server) as plex:
        with pytest.raises(EmptyLibraryError, match="No tracks match"):
            await create_shuffled_playlist(
                plex, machine_identifier="abc123", library_key="7", title="x",
                options=PlaylistOptions(filters=[("push", "1"), ("album.genre", "11"), ("pop", "1")]),
            )
    assert server.count("POST", "/playlists") == 0


@pytest.mark.asyncio
async def test_one_song_per_artist_is_applied_and_verified():
    tracks = [FakeTrack(str(1000 + i), title=f"Song {i}", artist=f"Artist {i % 12}") for i in range(600)]
    tracks += [FakeTrack(str(2000 + i), title=f"Comp {i}", artist="Various Artists") for i in range(5)]
    server = FakePlexServer(rich_tracks=tracks)
    async with client_for(server) as plex:
        result = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="One each",
            options=PlaylistOptions(dedupe="artist"),
        )
    artist_of = {t.key: t.artist for t in tracks}
    stored = server.playlists[result.playlist_key]
    named = [artist_of[k] for k in stored if artist_of[k] != "Various Artists"]
    assert sorted(named) == sorted(f"Artist {i}" for i in range(12))  # each artist exactly once
    assert sum(artist_of[k] == "Various Artists" for k in stored) == 5  # unattributed tracks all kept
    assert result.track_count == 17 and result.duplicates_skipped == 588


@pytest.mark.asyncio
async def test_new_playlists_are_marked_and_can_be_replaced_in_place():
    server = FakePlexServer(tracks=library(120))
    async with client_for(server) as plex:
        first = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="Daily"
        )
        assert server.playlist_meta[first.playlist_key]["summary"] == APP_MARKER
        before = list(server.playlists[first.playlist_key])
        second = await create_shuffled_playlist(
            plex, machine_identifier="abc123", library_key="7", title="ignored",
            options=PlaylistOptions(replace_playlist_key=first.playlist_key, limit=50),
        )
    assert second.playlist_key == first.playlist_key
    assert len(server.playlists) == 1
    assert len(server.playlists[first.playlist_key]) == 50
    assert server.playlists[first.playlist_key] != before[:50]
    assert server.count("DELETE", f"/playlists/{first.playlist_key}/items") == 1


@pytest.mark.parametrize(
    ("meta", "message"),
    [
        ({"summary": "My own mix"}, "made by this app"),
        ({"summary": APP_MARKER, "smart": "1"}, "Smart playlists"),
        (None, "no longer exists"),
    ],
)
@pytest.mark.asyncio
async def test_replace_refuses_playlists_it_did_not_make(meta, message):
    server = FakePlexServer(tracks=library(10))
    if meta is not None:
        server.playlists["555"] = ["1", "2"]
        server.playlist_meta["555"] = meta
    async with client_for(server) as plex:
        with pytest.raises(ReplaceRefusedError, match=message):
            await create_shuffled_playlist(
                plex, machine_identifier="abc123", library_key="7", title="x",
                options=PlaylistOptions(replace_playlist_key="555"),
            )
    assert server.count("DELETE", "/playlists") == 0
    if meta is not None:
        assert server.playlists["555"] == ["1", "2"]
