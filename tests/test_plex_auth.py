"""Tests for the Plex browser PIN flow."""
import httpx
import pytest

from plexamp_true_random.plex.auth import PlexPinClient, build_auth_url


def test_auth_url_contains_plex_code_and_client_identity():
    url = build_auth_url("sample-code")
    assert url.startswith("https://app.plex.tv/auth#?")
    assert "code=sample-code" in url
    assert "clientID=echolivity-plexamp-true-random" in url
    assert "Plexamp+True+Random" in url


@pytest.mark.asyncio
async def test_create_pin_posts_strong_pin_and_builds_auth_url():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "plex.tv"
        assert request.url.path == "/api/v2/pins"
        assert request.url.params["strong"] == "true"
        assert request.headers["X-Plex-Client-Identifier"] == "echolivity-plexamp-true-random"
        return httpx.Response(200, json={"id": 1234, "code": "a-long-pin-code"})

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        pin = await client.create_pin()

    assert pin.pin_id == 1234
    assert pin.code == "a-long-pin-code"
    assert "code=a-long-pin-code" in pin.auth_url


@pytest.mark.asyncio
async def test_check_pin_returns_unclaimed_then_claimed_token():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"id": 1234, "authToken": None})
        return httpx.Response(200, json={"id": 1234, "authToken": "account-token"})

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        waiting = await client.check_pin(1234)
        claimed = await client.check_pin(1234)

    assert waiting.claimed is False
    assert waiting.auth_token is None
    assert claimed.claimed is True
    assert claimed.auth_token == "account-token"


@pytest.mark.asyncio
async def test_pin_auth_failure_does_not_leak_secrets():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Exception) as error:
            await client.check_pin(1234)

    assert "account-token" not in str(error.value)


@pytest.mark.asyncio
async def test_pin_creation_rejects_malformed_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "not-an-id"})

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Exception):
            await client.create_pin()
