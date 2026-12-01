"""Minimal asynchronous Plex Media Server API client.

The client deliberately handles library discovery and track enumeration only.
Playlist mutation is kept out of this first connectivity milestone.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

import httpx


class PlexError(RuntimeError):
    """Base error for Plex API failures."""


class PlexAuthenticationError(PlexError):
    """The server rejected the supplied Plex token."""


class PlexProtocolError(PlexError):
    """The server returned an unexpected or invalid response."""


@dataclass(frozen=True, slots=True)
class PlexIdentity:
    machine_identifier: str
    version: str | None


@dataclass(frozen=True, slots=True)
class PlexLibrary:
    key: str
    title: str
    library_type: str


@dataclass(frozen=True, slots=True)
class PlexTrack:
    rating_key: str
    title: str
    artist: str | None
    album: str | None
    duration_ms: int | None
    track_number: int | None
    disc_number: int | None
    guid: str | None


def _validate_server_url(server_url: str) -> str:
    value = server_url.strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Plex server URL must be an absolute http:// or https:// URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Plex server URL must not contain credentials, query, or fragment")
    return value


def _xml_root(response: httpx.Response) -> ET.Element:
    try:
        return ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise PlexProtocolError("Plex returned invalid XML") from exc


class PlexClient:
    """Async Plex API client using a user-supplied server URL and token."""

    def __init__(
        self,
        server_url: str,
        token: str,
        *,
        timeout_seconds: float = 20.0,
        page_size: int = 1000,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.server_url = _validate_server_url(server_url)
        if not token or not token.strip():
            raise ValueError("A Plex token is required")
        if not 1 <= page_size <= 10000:
            raise ValueError("page_size must be between 1 and 10000")
        self.page_size = page_size
        self._http = httpx.AsyncClient(
            base_url=self.server_url,
            headers={
                "X-Plex-Token": token.strip(),
                "Accept": "application/xml",
                "X-Plex-Client-Identifier": "echolivity-plexamp-true-random",
                "X-Plex-Product": "Plexamp True Random",
                "X-Plex-Version": "0.1.0",
            },
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, *, params: dict[str, str | int] | None = None) -> httpx.Response:
        try:
            response = await self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise PlexError(f"Could not reach Plex server: {exc}") from exc
        if response.status_code in {401, 403}:
            raise PlexAuthenticationError("Plex rejected the token or access is not authorized")
        if response.is_redirect:
            raise PlexProtocolError("Plex redirected the API request; redirects are disabled to protect the token")
        if response.is_error:
            raise PlexError(f"Plex API returned HTTP {response.status_code}")
        return response

    async def identity(self) -> PlexIdentity:
        response = await self._get("/")
        root = _xml_root(response)
        machine_id = root.attrib.get("machineIdentifier")
        if not machine_id:
            raise PlexProtocolError("Plex identity response did not include machineIdentifier")
        return PlexIdentity(machine_identifier=machine_id, version=root.attrib.get("version"))

    async def libraries(self) -> list[PlexLibrary]:
        response = await self._get("/library/sections")
        root = _xml_root(response)
        libraries: list[PlexLibrary] = []
        for node in root.findall("Directory"):
            key = node.attrib.get("key")
            title = node.attrib.get("title")
            library_type = node.attrib.get("type", "")
            if key and title and library_type in {"artist", "music"}:
                libraries.append(PlexLibrary(key=key, title=title, library_type=library_type))
        return libraries

    async def iter_tracks(self, library_key: str) -> AsyncIterator[PlexTrack]:
        """Yield tracks in server order, fetching one bounded page at a time."""
        if not library_key.isdigit():
            raise ValueError("library_key must be a numeric Plex section key")

        start = 0
        reported_total: int | None = None
        while True:
            response = await self._get(
                f"/library/sections/{library_key}/all",
                params={
                    "type": 10,
                    "X-Plex-Container-Start": start,
                    "X-Plex-Container-Size": self.page_size,
                },
            )
            root = _xml_root(response)
            try:
                page_total = int(root.attrib.get("totalSize", root.attrib.get("size", "0")))
            except ValueError as exc:
                raise PlexProtocolError("Plex returned an invalid track count") from exc
            if reported_total is None:
                reported_total = page_total

            nodes = root.findall("Track")
            if not nodes:
                break

            for node in nodes:
                rating_key = node.attrib.get("ratingKey")
                title = node.attrib.get("title")
                if not rating_key or not title:
                    continue
                yield PlexTrack(
                    rating_key=rating_key,
                    title=title,
                    artist=node.attrib.get("grandparentTitle"),
                    album=node.attrib.get("parentTitle"),
                    duration_ms=_optional_int(node.attrib.get("duration")),
                    track_number=_optional_int(node.attrib.get("index")),
                    disc_number=_optional_int(node.attrib.get("parentIndex")),
                    guid=node.attrib.get("guid"),
                )

            start += len(nodes)
            if start >= reported_total or len(nodes) < self.page_size:
                break


def _optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None
