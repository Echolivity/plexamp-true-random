"""Tests for skipping duplicate songs."""
from __future__ import annotations

from collections import Counter
from itertools import permutations

import pytest
from fake_plex import FakePlexServer, FakeTrack

from plexamp_true_random.cycle import CycleStore, start_cycle
from plexamp_true_random.dedupe import drop_duplicates, normalise, song_key
from plexamp_true_random.playlist import PlaylistOptions, create_shuffled_playlist
from plexamp_true_random.plex.client import PlexClient, PlexTrack


def track(key, title, artist="Bob Marley & The Wailers", track_artist=None):
    return PlexTrack(rating_key=key, title=title, artist=artist, album=None, duration_ms=None,
                     track_number=None, disc_number=None, guid=None, track_artist=track_artist)


@pytest.mark.parametrize(("a", "b", "mode", "same"), [
    ("Roots Rock Reggae", "Roots, Rock, Reggae", "exact", True),
    ("Café del Mar", "CAFE DEL MAR", "exact", True),
    ("Rock & Roll", "Rock and Roll", "exact", True),
    ("Exodus", "Exodus (Remastered 2013)", "exact", False),
    ("Exodus", "Exodus (Remastered 2013)", "versions", True),
    ("Jamming", "Jamming - Live at the Rainbow", "versions", True),
    ("Jamming", "Jamming [12\" Mix]", "versions", True),
    ("Is This Love", "Could You Be Loved", "versions", False),
    ("سلام", "سلام!", "exact", True),  # non-Latin titles keep their letters
])
def test_title_matching(a, b, mode, same):
    assert (song_key(track("1", a), mode) == song_key(track("2", b), mode)) is same


def test_artists_must_match_and_track_artist_wins():
    assert song_key(track("1", "Intro", artist="A"), "exact") != song_key(track("2", "Intro", artist="B"), "exact")
    # Compilation: album artist "Various Artists", but the track artist is what counts
    comp = track("3", "Exodus", artist="Various Artists", track_artist="Bob Marley & The Wailers")
    assert song_key(comp, "exact") == song_key(track("4", "Exodus"), "exact")
    feat = track("5", "Exodus", track_artist="Bob Marley & The Wailers feat. Lee Perry")
    assert song_key(feat, "exact") != song_key(track("6", "Exodus"), "exact")
    assert song_key(feat, "versions") == song_key(track("6", "Exodus"), "versions")
    assert normalise("Bob Marley & The Wailers") == "bob marley and the wailers"


def test_untitled_tracks_are_never_merged():
    a, b = track("1", ""), track("2", "")
    assert drop_duplicates([a, b], "versions") == ([a, b], 0)


def test_first_copy_in_the_shuffle_is_kept():
    copies = [track("1", "Roots Rock Reggae"), track("2", "Roots, Rock, Reggae"), track("3", "Jamming")]
    kept, dropped = drop_duplicates([copies[1], copies[2], copies[0]], "exact")
    assert [t.rating_key for t in kept] == ["2", "3"] and dropped == 1


def test_each_copy_is_equally_likely_to_be_kept():
    copies = [track(str(i), "Same Song") for i in range(4)] + [track("9", "Other")]
    # Exhaustive: over every shuffle of the five tracks, each copy survives equally often.
    survivors = Counter()
    for order in permutations(copies):
        survivors[next(t for t in drop_duplicates(order, "exact")[0] if t.title == "Same Song").rating_key] += 1
    assert set(survivors.values()) == {30} and len(survivors) == 4  # 120 orders, 30 each


def songs(n_unique: int, copies: int) -> list[FakeTrack]:
    return [FakeTrack(str(10_000 + i * copies + c), title=f"Song {i}" + ("" if c == 0 else f" ({c})"),
                      artist=f"Artist {i % 5}") for i in range(n_unique) for c in range(copies)]


def client_for(server):
    return PlexClient("http://localhost:32400", "t", transport=server.transport())


@pytest.mark.asyncio
async def test_playlist_skips_duplicates_before_sampling():
    server = FakePlexServer(rich_tracks=[FakeTrack(str(10_000 + i), title=f"Song {i // 3}", artist="A")
                                          for i in range(90)])  # 30 songs, 3 copies each
    async with client_for(server) as plex:
        all_songs = await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7",
                                                   title="Unique", options=PlaylistOptions(dedupe="exact"))
        sample = await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7",
                                                title="Ten", options=PlaylistOptions(dedupe="exact", limit=10))
    titles = {t.key: t.title for t in server.rich_tracks}
    stored = server.playlists[all_songs.playlist_key]
    assert all_songs.track_count == 30 and all_songs.duplicates_skipped == 60
    assert len({titles[k] for k in stored}) == 30
    ten = server.playlists[sample.playlist_key]
    assert len(ten) == 10 and len({titles[k] for k in ten}) == 10


@pytest.mark.asyncio
async def test_versions_mode_and_cycles(tmp_path):
    server = FakePlexServer(rich_tracks=songs(40, 2))  # "Song 1" and "Song 1 (1)"
    async with client_for(server) as plex:
        exact = await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7",
                                               title="E", options=PlaylistOptions(dedupe="exact"))
        loose = await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7",
                                               title="V", options=PlaylistOptions(dedupe="versions"))
        cycle = await start_cycle(plex, CycleStore(tmp_path), machine_identifier="abc123", library_key="7",
                                  title="C", chunk_size=25, dedupe="versions")
    assert exact.track_count == 80 and loose.track_count == 40
    assert len(cycle.cycle.order) == 40 and cycle.cycle.dedupe == "versions"
