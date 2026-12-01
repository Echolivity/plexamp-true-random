"""Plex's Ed25519/JWT browser PIN authorization flow.

The initial PIN exchange signs a device JWT with aud and iss claims. The nonce
claim is used by the separate token-refresh flow, not by this PIN exchange.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .client import PlexError, PlexProtocolError
from .discovery import CLIENT_IDENTIFIER

PINS_URL = "https://clients.plex.tv/api/v2/pins"
AUTH_URL = "https://app.plex.tv/auth"
PRODUCT = "Plexamp True Random"


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _canonical_json(value: dict[str, object]) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


@dataclass(frozen=True, slots=True)
class PlexDeviceKey:
    """Ed25519 device identity. Persist private_bytes only in OS secure storage."""

    private_key: Ed25519PrivateKey

    @classmethod
    def generate(cls) -> PlexDeviceKey:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_private_bytes(cls, value: bytes) -> PlexDeviceKey:
        return cls(Ed25519PrivateKey.from_private_bytes(value))

    def private_bytes(self) -> bytes:
        return self.private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )

    @property
    def public_bytes(self) -> bytes:
        return self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @property
    def jwk(self) -> dict[str, str]:
        x = _b64url(self.public_bytes)
        thumbprint_input = _canonical_json({"crv": "Ed25519", "kty": "OKP", "x": x})
        kid = _b64url(hashlib.sha256(thumbprint_input).digest())
        return {"kty": "OKP", "crv": "Ed25519", "x": x, "kid": kid, "alg": "EdDSA"}

    def sign_pin_jwt(self, *, lifetime_seconds: int = 300) -> str:
        now = int(time.time())
        header = {"alg": "EdDSA", "typ": "JWT", "kid": self.jwk["kid"]}
        payload = {
            "aud": "plex.tv",
            "iss": CLIENT_IDENTIFIER,
            "iat": now,
            "exp": now + lifetime_seconds,
        }
        signing_input = f"{_b64url(_canonical_json(header))}.{_b64url(_canonical_json(payload))}"
        signature = self.private_key.sign(signing_input.encode("ascii"))
        return f"{signing_input}.{_b64url(signature)}"


@dataclass(frozen=True, slots=True)
class PlexPin:
    pin_id: int
    code: str
    auth_url: str


@dataclass(frozen=True, slots=True)
class PlexPinStatus:
    claimed: bool
    auth_token: str | None


def build_auth_url(code: str, *, product: str = PRODUCT) -> str:
    if not code:
        raise ValueError("PIN code is required")
    fragment = urlencode({
        "clientID": CLIENT_IDENTIFIER,
        "code": code,
        "context[device][product]": product,
    })
    return f"{AUTH_URL}#?{fragment}"


class PlexPinClient:
    """Create a PIN and exchange it for a Plex JWT using an Ed25519 device key."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            headers={
                "X-Plex-Product": PRODUCT,
                "X-Plex-Client-Identifier": CLIENT_IDENTIFIER,
            },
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

    async def create_pin(self, device_key: PlexDeviceKey) -> PlexPin:
        response = await self._request(
            "POST",
            PINS_URL,
            json={"jwk": device_key.jwk, "strong": True},
            headers={"Accept": "application/json"},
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

    async def check_pin(self, pin: PlexPin, device_key: PlexDeviceKey) -> PlexPinStatus:
        if pin.pin_id <= 0:
            raise ValueError("pin_id must be positive")
        device_jwt = device_key.sign_pin_jwt()
        response = await self._request(
            "GET",
            f"{PINS_URL}/{pin.pin_id}",
            params={"deviceJWT": device_jwt},
            headers={"Accept": "application/xml"},
        )
        # Some Plex clients receive a legacy token when JSON is requested for
        # this endpoint. XML returns the JWT authToken attribute reliably.
        try:
            if response.headers.get("content-type", "").lower().startswith("application/json"):
                payload = response.json()
                token = payload.get("authToken") if isinstance(payload, dict) else None
            else:
                root = ET.fromstring(response.content)
                token = root.attrib.get("authToken")
        except (ValueError, ET.ParseError) as exc:
            raise PlexProtocolError("Plex returned an invalid PIN status response") from exc
        if token is not None and not isinstance(token, str):
            raise PlexProtocolError("Plex returned an invalid authentication token")
        return PlexPinStatus(claimed=bool(token), auth_token=token or None)
