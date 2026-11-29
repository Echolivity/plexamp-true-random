"""Discover Plex Media Servers through the signed-in Plex account.

The account token is used only with plex.tv. Each discovered server's
resource-specific accessToken is then used for requests to that server.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .client import PlexError, PlexProtocolError

RESOURCES_URL = "https://plex.tv/api/v2/resources"
CLIENT_IDENTIFIER = "echolivity-plexamp-true-random"


@dataclass(frozen=True, slots=True)
class PlexConnection:
    uri: str
    local: bool
    relay: bool
    protocol: str


@dataclass(frozen=True, slots=True)
class PlexServerResource:
    name: str
    machine_identifier: str
    access_token: str
    connections: tuple[PlexConnection, ...]


def _as_bool(value: Any) -> bool:
    return value is True or value == 1 or value == "1"


def parse_resources(payload: Any) -> list[PlexServerResource]:
    """Parse Plex's resources JSON, retaining only accessible PMS resources."""
    if not isinstance(payload, list):
        raise PlexProtocolError("Plex resources response was not a JSON array")

    servers: list[PlexServerResource] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        provides = item.get("provides", "")
        if isinstance(provides, list):
            is_server = "server" in provides
        else:
            is_server = "server" in str(provides).split(",")
        if item.get("product") != "Plex Media Server" and not is_server:
            continue

        machine_id = item.get("clientIdentifier")
        access_token = item.get("accessToken")
        if not isinstance(machine_id, str) or not isinstance(access_token, str):
            continue

        raw_connections = item.get("connections", [])
        connections: list[PlexConnection] = []
        if isinstance(raw_connections, list):
            for connection in raw_connections:
                if not isinstance(connection, dict):
                    continue
                uri = connection.get("uri")
                if not isinstance(uri, str) or not uri.startswith(("https://", "http://")):
                    continue
                connections.append(
                    PlexConnection(
                        uri=uri.rstrip("/"),
                        local=_as_bool(connection.get("local")),
                        relay=_as_bool(connection.get("relay")),
                        protocol=str(connection.get("protocol", "")),
                    )
                )

        if connections:
            servers.append(
                PlexServerResource(
                    name=str(item.get("name") or "Plex Media Server"),
                    machine_identifier=machine_id,
                    access_token=access_token,
                    connections=tuple(connections),
                )
            )
    return servers


def rank_connections(connections: tuple[PlexConnection, ...]) -> list[PlexConnection]:
    """Prefer direct HTTPS, then direct HTTP; try relay only as a last resort."""
    return sorted(
        connections,
        key=lambda c: (
            c.relay,
            not c.local,
            c.protocol.lower() != "https",
        ),
    )


async def discover_servers(
    account_token: str,
    *,
    timeout_seconds: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[PlexServerResource]:
    """Discover servers visible to the account without logging or exposing tokens."""
    if not account_token or not account_token.strip():
        raise ValueError("A Plex account token is required")

    headers = {
        "Accept": "application/json",
        "X-Plex-Token": account_token.strip(),
        "X-Plex-Client-Identifier": CLIENT_IDENTIFIER,
        "X-Plex-Product": "Plexamp True Random",
        "X-Plex-Version": "0.1.0",
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers=headers,
        ) as client:
            response = await client.get(
                RESOURCES_URL,
                params={"includeHttps": "1", "includeRelay": "1", "includeIPv6": "1"},
            )
    except httpx.HTTPError as exc:
        raise PlexError(f"Could not contact Plex account services: {type(exc).__name__}") from exc

    if response.status_code in {401, 403}:
        raise PlexError("Plex account authentication failed")
    if response.is_redirect:
        raise PlexProtocolError("Plex account service redirected the discovery request")
    if response.is_error:
        raise PlexError(f"Plex resource discovery returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlexProtocolError("Plex resources response was not valid JSON") from exc
    return parse_resources(payload)
