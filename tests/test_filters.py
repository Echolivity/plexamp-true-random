"""Tests for reading the Plex filter schema and compiling rule groups."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime

import pytest
from fake_plex import META, FakePlexServer, FakeTrack

from plexamp_true_random.plex.client import PlexClient
from plexamp_true_random.plex.filters import (
    FilterError,
    compile_filters,
    parse_filter_schema,
)

SCHEMA = parse_filter_schema(ET.fromstring(f"<MediaContainer>{META}</MediaContainer>"))


def rule(field, operator, *values):
    return {"field": field, "operator": operator, "values": list(values)}


def test_schema_lists_supported_track_fields_with_choice_paths():
    keys = [f.key for f in SCHEMA.fields]
    # track.mood has no matching Filter for choices; track.thing has an unknown type
    assert keys == [
        "track.title", "album.genre", "album.year", "track.userRating", "track.addedAt",
        # added because Plex accepts them without listing them
        "track.duration", "track.index", "track.ratingCount", "track.lastRatedAt", "track.label",
    ]
    assert SCHEMA.field("track.label").choices_path == "/library/sections/7/label?type=10"
    assert SCHEMA.field("album.genre").choices_path == "/library/sections/7/genre?type=9"
    assert [o.key for o in SCHEMA.operators["integer"]] == ["=", "!=", ">>=", "<<="]
    public = SCHEMA.public()
    assert "choices_path" not in str(public)
    assert public["fields"][2] == {"key": "album.year", "title": "Album Year", "type": "integer", "sub_type": "year"}


def test_empty_filter_compiles_to_nothing():
    assert compile_filters(None, SCHEMA) == []
    assert compile_filters({"match": "all", "rules": []}, SCHEMA) == []


def test_nested_groups_compile_to_push_and_or_pop():
    tree = {"match": "all", "rules": [
        rule("album.genre", "=", "11", "13"),
        {"match": "any", "rules": [rule("album.year", ">>=", "1990"), rule("track.userRating", ">>=", "8")]},
    ]}
    assert compile_filters(tree, SCHEMA) == [
        ("push", "1"),
        ("album.genre", "11,13"),
        ("and", "1"),
        ("push", "1"),
        ("album.year>>", "1990"),
        ("or", "1"),
        ("track.userRating>>", "8"),
        ("pop", "1"),
        ("pop", "1"),
    ]


def test_string_operators_keep_their_server_keys():
    assert compile_filters({"match": "all", "rules": [rule("track.title", "!==", "Intro")]}, SCHEMA)[1] == (
        "track.title!=", "Intro",
    )


def test_dates_accept_relative_periods_and_calendar_dates():
    relative = compile_filters({"match": "all", "rules": [rule("track.addedAt", ">>=", "30d")]}, SCHEMA)
    assert relative[1] == ("track.addedAt>>", "-30d")
    absolute = compile_filters({"match": "all", "rules": [rule("track.addedAt", "<<=", "2024-05-31")]}, SCHEMA)
    assert absolute[1] == ("track.addedAt<<", str(int(datetime(2024, 5, 31).timestamp())))


@pytest.mark.parametrize(
    "tree",
    [
        {"match": "some", "rules": [rule("album.year", "=", "1990")]},
        {"match": "all", "rules": [rule("album.nope", "=", "1")]},
        {"match": "all", "rules": [rule("album.year", "==", "1990")]},  # string-only operator
        {"match": "all", "rules": [rule("album.year", "=", "nineteen")]},
        {"match": "all", "rules": [rule("album.year", "=")]},
        {"match": "all", "rules": [rule("track.addedAt", ">>=", "last week")]},
        {"match": "all", "rules": [{"match": "any", "rules": []}]},
        {"match": "all", "rules": [rule("album.year", "=", "1")] * 51},
        {"match": "all", "rules": [{"match": "all", "rules": [{"match": "all", "rules": [
            {"match": "all", "rules": [{"match": "all", "rules": [rule("album.year", "=", "1")]}]}]}]}]},
    ],
)
def test_invalid_trees_are_rejected(tree):
    with pytest.raises(FilterError):
        compile_filters(tree, SCHEMA)


@pytest.mark.asyncio
async def test_client_reads_schema_choices_counts_and_filtered_tracks():
    server = FakePlexServer(rich_tracks=[
        FakeTrack("1", "Exodus", genres=("11",), year=1977),
        FakeTrack("2", "Kaya", genres=("13",), year=1978),
        FakeTrack("3", "So What", genres=("12",), year=1959),
        FakeTrack("4", "Angel", genres=("11",), year=1998, rating=10),
    ])
    tree = {"match": "all", "rules": [
        rule("album.genre", "=", "11", "13"),
        {"match": "any", "rules": [rule("album.year", "<<=", "1978"), rule("track.userRating", ">>=", "8")]},
    ]}
    async with PlexClient("http://localhost:32400", "t", transport=server.transport()) as plex:
        schema = await plex.filter_schema("7")
        choices = await plex.filter_choices(schema.field("album.genre").choices_path)
        params = compile_filters(tree, schema)
        count = await plex.count_tracks("7", params)
        keys = [t.rating_key async for t in plex.iter_tracks("7", params)]
        with pytest.raises(ValueError):
            await plex.filter_choices("/playlists")
    assert choices == [("11", "Rock"), ("12", "Jazz"), ("13", "Dub")]
    # Rock or Dub, and (before 1978 or rated above 8): Exodus (1977) and Angel (rated 10).
    # Kaya is Dub but from 1978 and unrated; So What is Jazz.
    assert count == 2
    assert keys == ["1", "4"]


@pytest.mark.asyncio
async def test_filter_markers_reach_plex_in_exact_order():
    # Regression: httpx groups repeated query keys, which moved the second
    # "push" next to the first and silently changed the filter's meaning.
    server = FakePlexServer(rich_tracks=[FakeTrack("1")])
    params = [("push", "1"), ("album.genre", "11"), ("and", "1"), ("push", "1"),
              ("album.year>>", "1990"), ("or", "1"), ("album.year<<", "1960"), ("pop", "1"), ("pop", "1")]
    async with PlexClient("http://localhost:32400", "t", transport=server.transport()) as plex:
        await plex.count_tracks("7", params)
    query = server.requests[-1].url.query.decode()
    assert query.startswith(
        "type=10&push=1&album.genre=11&and=1&push=1&album.year%3E%3E=1990&or=1&album.year%3C%3C=1960&pop=1&pop=1&"
    )
