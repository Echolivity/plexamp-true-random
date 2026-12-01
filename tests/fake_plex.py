"""A small in-memory stand-in for the Plex endpoints used by playlist creation."""
from __future__ import annotations

from dataclasses import dataclass, field
from xml.sax.saxutils import quoteattr

import httpx

URI_PREFIX = "server://{machine}/com.plexapp.plugins.library/library/metadata/"


@dataclass
class FakePlexServer:
    machine_identifier: str = "abc123"
    library_key: str = "7"
    tracks: list[tuple[str, str]] = field(default_factory=list)  # (rating_key, title)
    playlists: dict[str, list[str]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    reorder_on_read: bool = False
    drop_on_read: int = 0
    _next_key: int = 9000

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _keys_from_uri(self, uri: str) -> list[str]:
        prefix = URI_PREFIX.format(machine=self.machine_identifier)
        assert uri.startswith(prefix), uri
        return uri[len(prefix):].split(",")

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, params, method = request.url.path, request.url.params, request.method
        if method == "GET" and path == "/":
            return self._xml(f'<MediaContainer machineIdentifier="{self.machine_identifier}"/>')
        if method == "GET" and path == f"/library/sections/{self.library_key}/all":
            start = int(params["X-Plex-Container-Start"])
            size = int(params["X-Plex-Container-Size"])
            page = self.tracks[start : start + size]
            body = "".join(
                f"<Track ratingKey={quoteattr(k)} title={quoteattr(t)}/>" if t
                else f"<Track ratingKey={quoteattr(k)}/>"
                for k, t in page
            )
            return self._xml(f'<MediaContainer totalSize="{len(self.tracks)}">{body}</MediaContainer>')
        if method == "POST" and path == "/playlists":
            assert params["type"] == "audio" and params["smart"] == "0"
            key = str(self._next_key)
            self._next_key += 1
            self.playlists[key] = self._keys_from_uri(params["uri"])
            return self._xml(
                f'<MediaContainer size="1"><Playlist ratingKey="{key}" '
                f'title={quoteattr(params["title"])} leafCount="{len(self.playlists[key])}"/>'
                "</MediaContainer>"
            )
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "playlists" and parts[2] == "items":
            items = self.playlists.get(parts[1])
            if items is None:
                return httpx.Response(404)
            if method == "PUT":
                items.extend(self._keys_from_uri(params["uri"]))
                return self._xml("<MediaContainer/>")
            if method == "GET":
                stored = list(items)
                if self.reorder_on_read and len(stored) > 2:
                    stored[1], stored[2] = stored[2], stored[1]
                if self.drop_on_read:
                    stored = stored[: -self.drop_on_read]
                start = int(params.get("X-Plex-Container-Start", 0))
                size = int(params.get("X-Plex-Container-Size", len(stored)))
                body = "".join(f'<Track ratingKey="{k}"/>' for k in stored[start : start + size])
                return self._xml(f'<MediaContainer totalSize="{len(stored)}">{body}</MediaContainer>')
        return httpx.Response(404)

    @staticmethod
    def _xml(body: str) -> httpx.Response:
        return httpx.Response(200, content=body.encode())

    def count(self, method: str, path_prefix: str) -> int:
        return sum(
            1 for r in self.requests if r.method == method and r.url.path.startswith(path_prefix)
        )
