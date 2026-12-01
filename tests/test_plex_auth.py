"""Tests for Plex's Ed25519/JWT browser PIN flow."""
import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from plexamp_true_random.plex.auth import (
    PlexDeviceKey,
    PlexPin,
    PlexPinClient,
    build_auth_url,
)


def decode_segment(value: str) -> dict:
    padded = value + "=" * (-len(value) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def test_device_key_exports_jwk_and_signs_pin_jwt():
    key = PlexDeviceKey.generate()
    jwk = key.jwk
    assert jwk["kty"] == "OKP"
    assert jwk["crv"] == "Ed25519"
    assert jwk["alg"] == "EdDSA"
    assert jwk["kid"]

    token = key.sign_pin_jwt()
    header_part, payload_part, signature_part = token.split(".")
    header = decode_segment(header_part)
    payload = decode_segment(payload_part)
    signature = base64.urlsafe_b64decode(signature_part + "=" * (-len(signature_part) % 4))
    Ed25519PublicKey.from_public_bytes(key.public_bytes).verify(
        signature, f"{header_part}.{payload_part}".encode("ascii")
    )
    assert header["alg"] == "EdDSA"
    assert header["kid"] == jwk["kid"]
    assert payload["aud"] == "plex.tv"
    assert payload["iss"] == "echolivity-plexamp-true-random"
    assert "nonce" not in payload


def test_device_key_round_trips_private_bytes():
    original = PlexDeviceKey.generate()
    restored = PlexDeviceKey.from_private_bytes(original.private_bytes())
    assert restored.public_bytes == original.public_bytes
    assert restored.jwk == original.jwk


def test_auth_url_contains_plex_code_and_client_identity():
    url = build_auth_url("sample-code")
    assert url.startswith("https://app.plex.tv/auth#?")
    assert "code=sample-code" in url
    assert "clientID=echolivity-plexamp-true-random" in url


@pytest.mark.asyncio
async def test_create_pin_registers_jwk_with_plex():
    key = PlexDeviceKey.generate()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "clients.plex.tv"
        assert request.url.path == "/api/v2/pins"
        payload = json.loads(request.content)
        assert payload["strong"] is True
        assert payload["jwk"] == key.jwk
        return httpx.Response(200, json={"id": 1234, "code": "long-pin-code"})

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        pin = await client.create_pin(key)

    assert pin.pin_id == 1234
    assert pin.code == "long-pin-code"
    assert "code=long-pin-code" in pin.auth_url


@pytest.mark.asyncio
async def test_check_pin_exchanges_signed_device_jwt_for_auth_token():
    key = PlexDeviceKey.generate()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "clients.plex.tv"
        assert request.url.path == "/api/v2/pins/1234"
        assert request.headers["Accept"] == "application/xml"
        device_jwt = request.url.params["deviceJWT"]
        header_part, payload_part, signature_part = device_jwt.split(".")
        payload = decode_segment(payload_part)
        signature = base64.urlsafe_b64decode(signature_part + "=" * (-len(signature_part) % 4))
        Ed25519PublicKey.from_public_bytes(key.public_bytes).verify(
            signature, f"{header_part}.{payload_part}".encode("ascii")
        )
        assert payload["aud"] == "plex.tv"
        assert payload["iss"] == "echolivity-plexamp-true-random"
        assert "nonce" not in payload
        return httpx.Response(200, json={"id": 1234, "authToken": "plex-jwt-token"})

    pin = PlexPin(pin_id=1234, code="pin-code", auth_url="https://app.plex.tv/auth")
    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        status = await client.check_pin(pin, key)

    assert status.claimed
    assert status.auth_token == "plex-jwt-token"


@pytest.mark.asyncio
async def test_check_pin_parses_xml_jwt_auth_token():
    key = PlexDeviceKey.generate()
    pin = PlexPin(pin_id=5678, code="code", auth_url="https://app.plex.tv/auth")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/xml"},
            content=b'<Pin id="5678" authToken="eyJ.jwt.token" />',
        )

    async with PlexPinClient(transport=httpx.MockTransport(handler)) as client:
        status = await client.check_pin(pin, key)

    assert status.claimed is True
    assert status.auth_token == "eyJ.jwt.token"
