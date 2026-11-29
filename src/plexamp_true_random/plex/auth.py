"""Plex's browser-based PIN authorization flow.

This implements Plex's currently documented opaque-token PIN flow. The resulting
account token is intended for Plex account resource discovery; the per-server
access token returned by resource discovery is used for PMS API requests.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from .discovery import CLIENT_IDENTIFIER
from .client import PlexError, PlexProtocolError

PINS_URL = "https://plex.tv/api/v2/pins"
AUTH_URL = "https://app.plex.tv/auth"


@dataclass(frozen=True, slots=True)
class PlexPin:
    pin_id: int
    code: str
    auth_url: str


@dataclass(frozen=True, slots=True)
class PlexPinStatus:
    claimed: bool
    auth_token: str | None


def build_auth_url(code: str, *, product: str = "Plexamp True Random") -> str:
    if not code:
        raise ValueError("PIN code is required")
    fragment = urlencode({
        "clientID": CLIENT_IDENTIFIER,
        "code": code,
        "context[device][product]": product,
    })
    return f"{AUTH_URL}#?{fragment}"


class PlexPinClient:
    """Create and poll Plex PINs without asking the user for a password."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            headers={
                "Accept": "application/json",
                "X-Plex-Product": "Plexamp True Random",
                "X-Plex-Client-Identifier": CLIENT_IDENTIFIER,
            },
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def __aenter__(self) -> "PlexPinClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise PlexError(f"Could not contact Plex authentication service: {type(exc).__name__}") from exc
        if response.is_redirect:
            raise PlexProtocolError("Plex authentication service redirected the request")
        if response.status_code in {401, 403}:
            raise PlexError("Plex rejected the authentication request")
        if response.status_code == 429:
            raise PlexError("Plex authentication rate limit reached; wait before trying again")
        if response.is_error:
            raise PlexError(f"Plex authentication returned HTTP {response.status_code}")
        return response

    async def create_pin(self) -> PlexPin:
        response = await self._request(
            "POST",
            PINS_URL,
            params={"strong": "true"},
        )
        try:
            payload = response.json()
            pin_id = int(payload["id"])
            code = str(payload["code"])
        except (ValueError, TypeError, KeyError) as exc:
            raise PlexProtocolError("Plex returned an invalid PIN response") from exc
        if pin_id <= 0 or not code:
            raise PlexProtocolError("Plex returned an invalid PIN response")
        return PlexPin(pin_id=pin_id, code=code, auth_url=build_auth_url(code))

    async def check_pin(self, pin_id: int) -> PlexPinStatus:
        if pin_id <= 0:
            raise ValueError("pin_id must be positive")
        response = await self._request("GET", f"{PINS_URL}/{pin_id}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PlexProtocolError("Plex returned an invalid PIN status response") from exc
        if not isinstance(payload, dict):
            raise PlexProtocolError("Plex returned an invalid PIN status response")
        token = payload.get("authToken")
        if token is not None and not isinstance(token, str):
            raise PlexProtocolError("Plex returned an invalid authentication token")
        return PlexPinStatus(claimed=bool(token), auth_token=token or None)
