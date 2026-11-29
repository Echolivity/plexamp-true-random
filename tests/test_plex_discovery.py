"""Tests for Plex account resource discovery."""
import httpx
import pytest

from plexamp_true_random.plex.discovery import (
    PlexConnection,
    discover_servers,
    parse_resources,
    rank_connections,
)


def test_parse_resources_filters_non_server_and_keeps_server_token():
    servers = parse_resources([
        {
            "name": "Home Plex",
            "product": "Plex Media Server",
            "clientIdentifier": "machine-1",
            "accessToken": "server-token",
            "connections": [
                {"uri": "http://192.168.1.4:32400", "local": True, "relay": False, "protocol": "http"},
                {"uri": "https://relay.example", "local": False, "relay": True, "protocol": "https"},
            ],
        },
        {
            "name": "Plexamp",
            "product": "Plexamp",
            "clientIdentifier": "client-1",
            "accessToken": "ignored",
            "connections": [{"uri": "https://example.test", "local": False}],
        },
    ])

    assert len(servers) == 1
    assert servers[0].machine_identifier == "machine-1"
    assert servers[0].access_token == "server-token"
    assert len(servers[0].connections) == 2


def test_connection_ranking_prefers_direct_local_https_then_direct_http_then_relay():
    connections = (
        PlexConnection("https://relay.test", False, True, "https"),
        PlexConnection("http://remote.test", False, False, "http"),
        PlexConnection("https://local.test", True, False, "https"),
    )
    ranked = rank_connections(connections)
    assert [item.uri for item in ranked] == [
        "https://local.test",
        "http://remote.test",
        "https://relay.test",
    ]


@pytest.mark.asyncio
async def test_discover_servers_uses_account_token_and_resources_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "plex.tv"
        assert request.url.path == "/api/v2/resources"
        assert request.headers["X-Plex-Token"] == "account-token"
        assert request.url.params["includeRelay"] == "1"
        return httpx.Response(200, json=[{
            "name": "Remote PMS",
            "product": "Plex Media Server",
            "clientIdentifier": "remote-machine",
            "accessToken": "server-specific-token",
            "connections": [{
                "uri": "https://remote.example:32400",
                "local": False,
                "relay": False,
                "protocol": "https",
            }],
        }])

    servers = await discover_servers(
        "account-token",
        transport=httpx.MockTransport(handler),
    )
    assert len(servers) == 1
    assert servers[0].name == "Remote PMS"
    assert servers[0].access_token == "server-specific-token"


@pytest.mark.asyncio
async def test_discovery_auth_failure_does_not_leak_account_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    with pytest.raises(Exception) as error:
        await discover_servers(
            "sensitive-account-token",
            transport=httpx.MockTransport(handler),
        )
    assert "sensitive-account-token" not in str(error.value)
