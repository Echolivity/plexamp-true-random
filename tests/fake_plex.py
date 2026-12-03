"""A small in-memory stand-in for the Plex endpoints used by playlist creation."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl
from xml.sax.saxutils import quoteattr

import httpx

URI_PREFIX = "server://{machine}/com.plexapp.plugins.library/library/metadata/"
_FILTER_PARAM = re.compile(r"([A-Za-z]+\.[A-Za-z]+)([!<>=]*)")

META = """<Meta>
  <Type key="/library/sections/7/all?type=8" type="artist" title="Artists">
    <Filter filter="genre" filterType="string" key="/library/sections/7/genre?type=8" title="Genre" type="filter"/>
  </Type>
  <Type key="/library/sections/7/all?type=9" type="album" title="Albums">
    <Filter filter="genre" filterType="string" key="/library/sections/7/genre?type=9" title="Genre" type="filter"/>
  </Type>
  <Type key="/library/sections/7/all?type=10" type="track" title="Tracks">
    <Field key="track.title" title="Track Title" type="string"/>
    <Field key="album.genre" title="Album Genre" type="tag"/>
    <Field key="album.year" title="Album Year" type="integer" subType="year"/>
    <Field key="track.userRating" title="Track Rating" type="integer" subType="rating"/>
    <Field key="track.addedAt" title="Date Added" type="date"/>
    <Field key="track.mood" title="Track Mood" type="tag"/>
    <Field key="track.thing" title="Unsupported" type="mystery"/>
  </Type>
  <FieldType type="string">
    <Operator key="=" title="contains"/><Operator key="!=" title="does not contain"/>
    <Operator key="==" title="is"/><Operator key="!==" title="is not"/>
  </FieldType>
  <FieldType type="integer">
    <Operator key="=" title="is"/><Operator key="!=" title="is not"/>
    <Operator key="&gt;&gt;=" title="is greater than"/><Operator key="&lt;&lt;=" title="is less than"/>
  </FieldType>
  <FieldType type="tag"><Operator key="=" title="is"/><Operator key="!=" title="is not"/></FieldType>
  <FieldType type="date">
    <Operator key="&gt;&gt;=" title="is after"/><Operator key="&lt;&lt;=" title="is before"/>
  </FieldType>
</Meta>"""


@dataclass
class FakeTrack:
    key: str
    title: str = ""
    artist: str = "Artist"
    album: str = "Album"
    genres: tuple[str, ...] = ()  # album genre tag ids
    year: int = 2000
    rating: int = 0

    def value(self, field_key: str) -> Any:
        return {
            "track.title": self.title,
            "album.genre": self.genres,
            "album.year": self.year,
            "track.userRating": self.rating,
        }[field_key]


@dataclass
class FakePlexServer:
    machine_identifier: str = "abc123"
    library_key: str = "7"
    tracks: list[tuple[str, str]] = field(default_factory=list)  # (rating_key, title)
    rich_tracks: list[FakeTrack] | None = None
    genres: dict[str, str] = field(default_factory=lambda: {"11": "Rock", "12": "Jazz", "13": "Dub"})
    playlists: dict[str, list[str]] = field(default_factory=dict)
    playlist_meta: dict[str, dict[str, str]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    reorder_on_read: bool = False
    drop_on_read: int = 0
    fail_put_after: int | None = None  # answer 500 to item PUTs after this many succeed
    on_library_page: Any = None  # called with the page start before each library page is served
    _puts: int = 0
    _next_key: int = 9000

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def all_tracks(self) -> list[FakeTrack]:
        if self.rich_tracks is None:
            self.rich_tracks = [FakeTrack(key=k, title=t) for k, t in self.tracks]
        return self.rich_tracks

    def _keys_from_uri(self, uri: str) -> list[str]:
        prefix = URI_PREFIX.format(machine=self.machine_identifier)
        assert uri.startswith(prefix), uri
        return uri[len(prefix):].split(",")

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, params, method = request.url.path, request.url.params, request.method
        self._ordered = parse_qsl(request.url.query.decode(), keep_blank_values=True)
        if method == "GET" and path == "/":
            return self._xml(f'<MediaContainer machineIdentifier="{self.machine_identifier}"/>')
        if method == "GET" and path == f"/library/sections/{self.library_key}/all":
            return self._library(params)
        if method == "GET" and path == f"/library/sections/{self.library_key}/genre":
            body = "".join(f'<Directory key="{k}" title="{t}"/>' for k, t in self.genres.items())
            return self._xml(f"<MediaContainer>{body}</MediaContainer>")
        if method == "GET" and path.startswith("/library/metadata/"):
            wanted = path.rsplit("/", 1)[1].split(",")
            known = {t.key for t in self.all_tracks()}
            found = [k for k in wanted if k in known]
            if not found:
                return httpx.Response(404)
            return self._xml("<MediaContainer>" + "".join(f'<Track ratingKey="{k}"/>' for k in found) + "</MediaContainer>")
        if path == "/playlists":
            return self._playlists(method, params)
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "playlists" and method == "PUT":
            if parts[1] not in self.playlists:
                return httpx.Response(404)
            self.playlist_meta.setdefault(parts[1], {})["summary"] = params["summary.value"]
            return self._xml("<MediaContainer/>")
        if len(parts) == 3 and parts[0] == "playlists" and parts[2] == "items":
            return self._items(parts[1], method, params)
        return httpx.Response(404)

    def _library(self, params: httpx.QueryParams) -> httpx.Response:
        if params.get("includeMeta") == "1":
            return self._xml(f'<MediaContainer size="0">{META}</MediaContainer>')
        items = self._ordered  # raw order, exactly as Plex would read it
        tracks = self.all_tracks()
        has_filters = any(_FILTER_PARAM.fullmatch(name) or name == "push" for name, _ in items)
        matching = [t for t in tracks if self._matches(t, items)] if has_filters else tracks
        start = int(params["X-Plex-Container-Start"])
        size = int(params["X-Plex-Container-Size"])
        if size and self.on_library_page:
            self.on_library_page(start)
            matching = [t for t in self.all_tracks() if self._matches(t, items)] if has_filters else self.all_tracks()
        body = "".join(
            f"<Track ratingKey={quoteattr(t.key)} grandparentTitle={quoteattr(t.artist)} "
            f"parentTitle={quoteattr(t.album)}"
            + (f" title={quoteattr(t.title)}" if t.title else "")
            + "/>"
            for t in matching[start : start + size]
        )
        return self._xml(f'<MediaContainer totalSize="{len(matching)}">{body}</MediaContainer>')

    def _playlists(self, method: str, params: httpx.QueryParams) -> httpx.Response:
        if method == "GET":
            body = "".join(
                f'<Playlist ratingKey="{k}" '
                f'title={quoteattr(self.playlist_meta.get(k, {}).get("title", "P"))} '
                f'smart="{self.playlist_meta.get(k, {}).get("smart", "0")}" '
                f'summary={quoteattr(self.playlist_meta.get(k, {}).get("summary", ""))} '
                f'leafCount="{len(items)}"/>'
                for k, items in self.playlists.items()
            )
            return self._xml(f"<MediaContainer>{body}</MediaContainer>")
        assert method == "POST"
        assert params["type"] == "audio" and params["smart"] == "0"
        key = str(self._next_key)
        self._next_key += 1
        self.playlists[key] = self._keys_from_uri(params["uri"])
        self.playlist_meta[key] = {"title": params["title"]}
        return self._xml(
            f'<MediaContainer size="1"><Playlist ratingKey="{key}" '
            f'title={quoteattr(params["title"])} leafCount="{len(self.playlists[key])}"/>'
            "</MediaContainer>"
        )

    def _items(self, key: str, method: str, params: httpx.QueryParams) -> httpx.Response:
        items = self.playlists.get(key)
        if items is None:
            return httpx.Response(404)
        if method == "DELETE":
            items.clear()
            return self._xml("<MediaContainer/>")
        if method == "PUT":
            if self.fail_put_after is not None and self._puts >= self.fail_put_after:
                return httpx.Response(500)
            self._puts += 1
            items.extend(self._keys_from_uri(params["uri"]))
            return self._xml("<MediaContainer/>")
        stored = list(items)
        if self.reorder_on_read and len(stored) > 2:
            stored[1], stored[2] = stored[2], stored[1]
        if self.drop_on_read:
            stored = stored[: -self.drop_on_read]
        start = int(params.get("X-Plex-Container-Start", 0))
        size = int(params.get("X-Plex-Container-Size", len(stored)))
        body = "".join(f'<Track ratingKey="{k}"/>' for k in stored[start : start + size])
        return self._xml(f'<MediaContainer totalSize="{len(stored)}">{body}</MediaContainer>')

    # --- a tiny evaluator for Plex advanced filter parameters ----------------

    def _matches(self, track: FakeTrack, params: list[tuple[str, str]]) -> bool:
        stack: list[list[Any]] = [["and"]]  # each frame: [joiner, *results]
        for name, value in params:
            if name == "push":
                stack.append(["and"])
            elif name in {"and", "or"}:
                stack[-1][0] = name
            elif name == "pop":
                frame = stack.pop()
                stack[-1].append(self._combine(frame))
            elif match := _FILTER_PARAM.fullmatch(name):
                stack[-1].append(self._rule(track, match[1], match[2] + "=", value))
        assert len(stack) == 1, "unbalanced push/pop"
        return self._combine(stack[0])

    @staticmethod
    def _combine(frame: list[Any]) -> bool:
        joiner, results = frame[0], frame[1:]
        if not results:
            return True
        return all(results) if joiner == "and" else any(results)

    @staticmethod
    def _rule(track: FakeTrack, field_key: str, operator: str, raw: str) -> bool:
        actual = track.value(field_key)
        wanted = raw.split(",")
        if isinstance(actual, tuple):
            hit = any(w in actual for w in wanted)
            return hit if operator == "=" else not hit
        if isinstance(actual, int):
            number = int(raw)
            return {
                "=": actual == number, "!=": actual != number,
                ">>=": actual > number, "<<=": actual < number,
            }[operator]
        text = str(actual).lower()
        return {
            "=": any(w.lower() in text for w in wanted),
            "!=": all(w.lower() not in text for w in wanted),
            "==": text in {w.lower() for w in wanted},
            "!==": text not in {w.lower() for w in wanted},
        }[operator]

    @staticmethod
    def _xml(body: str) -> httpx.Response:
        return httpx.Response(200, content=body.encode())

    def count(self, method: str, path_prefix: str) -> int:
        return sum(
            1 for r in self.requests if r.method == method and r.url.path.startswith(path_prefix)
        )
