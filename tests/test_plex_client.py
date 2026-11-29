import httpx
import pytest

from plexamp_true_random.plex.client import (
    PlexAuthenticationError,
    PlexClient,
    PlexLibrary,
)


@pytest.mark.asyncio
async def test_identity_and_music_library_discovery():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Plex-Token"] == "test-token"
        if request.url.path == "/":
            return httpx.Response(
                200,
                content=b'<MediaContainer machineIdentifier="server-123" version="1.2.3"/>',
            )
        return httpx.Response(
            200,
            content=b'<MediaContainer><Directory key="7" title="Music" type="artist"/><Directory key="8" title="Movies" type="movie"/></MediaContainer>',
        )

    async with PlexClient(
        "http://localhost:32400", "test-token",
        transport=httpx.MockTransport(handler),
    ) as plex:
        identity = await plex.identity()
        libraries = await plex.libraries()

    assert identity.machine_identifier == "server-123"
    assert identity.version == "1.2.3"
    assert libraries == [PlexLibrary(key="7", title="Music", library_type="artist")]


@pytest.mark.asyncio
async def test_track_enumeration_uses_pages_and_preserves_rating_keys():
    requested_starts = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["X-Plex-Container-Start"])
        requested_starts.append(start)
        if start == 0:
            return httpx.Response(
                200,
                content=b'<MediaContainer totalSize="3"><Track ratingKey="101" title="One" grandparentTitle="Artist" parentTitle="Album" duration="180000" index="1" parentIndex="1"/><Track ratingKey="102" title="Two" grandparentTitle="Artist" parentTitle="Album" index="2"/></MediaContainer>',
            )
        return httpx.Response(
            200,
            content=b'<MediaContainer totalSize="3"><Track ratingKey="103" title="Three"/></MediaContainer>',
        )

    async with PlexClient(
        "http://localhost:32400", "test-token", page_size=2,
        transport=httpx.MockTransport(handler),
    ) as plex:
        tracks = [track async for track in plex.iter_tracks("7")]

    assert requested_starts == [0, 2]
    assert [track.rating_key for track in tracks] == ["101", "102", "103"]
    assert tracks[0].artist == "Artist"
    assert tracks[0].duration_ms == 180000


@pytest.mark.asyncio
async def test_invalid_token_is_reported_without_leaking_it():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    async with PlexClient(
        "http://localhost:32400", "secret-token",
        transport=httpx.MockTransport(handler),
    ) as plex:
        with pytest.raises(PlexAuthenticationError) as error:
            await plex.identity()

    assert "secret-token" not in str(error.value)


def test_rejects_server_urls_with_embedded_credentials():
    with pytest.raises(ValueError):
        PlexClient("http://user:pass@localhost:32400", "token")
