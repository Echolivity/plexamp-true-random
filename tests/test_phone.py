"""Tests for optional phone access: pairing, route guard and the extra listener."""
from __future__ import annotations

import json
import signal

import httpx
import pytest
from fastapi.testclient import TestClient

from plexamp_true_random import main, phone
from plexamp_true_random.phone import (
    MAX_ATTEMPTS,
    MAX_DEVICES,
    PHONE_PORT,
    PairingError,
    PhoneAccess,
    phone_route_allowed,
)

ANDROID = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36"


class MemoryStore:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}

    def get_secret(self, account: str) -> str | None:
        return self.secrets.get(account)

    def set_secret(self, account: str, value: str) -> None:
        self.secrets[account] = value


def access(store: MemoryStore | None = None) -> PhoneAccess:
    store = store or MemoryStore()
    return PhoneAccess(lambda: store)


# --- pairing -------------------------------------------------------------------


def test_pairing_creates_a_hashed_session_that_survives_restarts():
    store = MemoryStore()
    phone_access = access(store)
    code = phone_access.new_code()
    token = phone_access.pair(code, ANDROID)
    assert phone_access.session_valid(token)
    assert not phone_access.session_valid("guess")
    assert not phone_access.session_valid(None)
    saved = store.secrets["phone-access"]
    assert token not in saved  # only the hash is stored
    assert json.loads(saved)["devices"][0]["name"] == "Android phone"
    assert access(store).session_valid(token)  # a fresh app instance still knows the phone


def test_a_code_pairs_only_one_phone():
    phone_access = access()
    code = phone_access.new_code()
    phone_access.pair(code, ANDROID)
    with pytest.raises(PairingError, match="No pairing code"):
        phone_access.pair(code, ANDROID)


def test_wrong_codes_cancel_the_code_after_the_limit():
    phone_access = access()
    code = phone_access.new_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(MAX_ATTEMPTS - 1):
        with pytest.raises(PairingError, match="isn't right"):
            phone_access.pair(wrong, ANDROID)
    with pytest.raises(PairingError, match="Too many"):
        phone_access.pair(wrong, ANDROID)
    with pytest.raises(PairingError, match="No pairing code"):
        phone_access.pair(code, ANDROID)  # even the right code no longer works


def test_codes_expire(monkeypatch):
    phone_access = access()
    now = [1000.0]
    monkeypatch.setattr(phone.time, "monotonic", lambda: now[0])
    code = phone_access.new_code()
    now[0] += phone.CODE_TTL_SECONDS + 1
    with pytest.raises(PairingError, match="No pairing code"):
        phone_access.pair(code, ANDROID)


def test_device_limit_and_removal():
    phone_access = access()
    tokens = [phone_access.pair(phone_access.new_code(), ANDROID) for _ in range(MAX_DEVICES)]
    with pytest.raises(PairingError, match="already paired"):
        phone_access.pair(phone_access.new_code(), ANDROID)
    first = phone_access.devices[0].id
    assert phone_access.remove_device(first)
    assert not phone_access.session_valid(tokens[0])
    assert phone_access.session_valid(tokens[1])
    assert not phone_access.remove_device(first)


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("/", True), ("/static/app.css", True), ("/api/session", True),
        ("/api/plex/servers", True), ("/api/plex/servers/abc/playlists", True),
        ("/api/plex/libraries/abc/7/filters", True), ("/api/plex/playlists", True),
        ("/api/plex/playlists/active", True), ("/api/plex/playlists/jobs/x", True),
        ("/api/plex/connect", False), ("/api/plex/pin/1", False), ("/api/plex/disconnect", False),
        ("/api/phone", False), ("/api/phone/enable", False), ("/api/phone/devices/abcd1234", False),
        ("/docs", False), ("/openapi.json", False), ("/api/plex/servers/abc/other", False),
    ],
)
def test_phone_route_allowlist(path, allowed):
    assert phone_route_allowed(path) is allowed


# --- the guard, through the app ------------------------------------------------


@pytest.fixture
def phone_app(monkeypatch):
    store = MemoryStore()
    phone_access = access(store)
    phone_access.lan_ip = "192.168.1.5"
    monkeypatch.setattr(main, "_phone", phone_access)
    monkeypatch.setattr(main, "_store", store)
    return phone_access


def phone_client() -> TestClient:
    return TestClient(main.app, base_url=f"http://192.168.1.5:{PHONE_PORT}", follow_redirects=False)


def test_unpaired_phone_is_sent_to_pairing(phone_app):
    client = phone_client()
    home = client.get("/")
    assert home.status_code == 303 and home.headers["location"] == "/pair"
    assert client.get("/api/plex/servers").status_code == 401
    assert client.get("/pair").status_code == 200
    assert "Pair this phone" in client.get("/pair").text
    assert client.get("/static/app.css").status_code == 200  # the pairing page needs its styles


def test_paired_phone_can_use_allowed_routes_only(phone_app):
    client = phone_client()
    bad = client.post("/api/phone/pair", json={"code": "nope"})
    assert bad.status_code == 400
    code = phone_app.new_code()
    good = client.post("/api/phone/pair", json={"code": code[:3] + " " + code[3:]},
                       headers={"user-agent": ANDROID})
    assert good.status_code == 200
    cookie = good.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/session").json() == {"phone": True}
    assert client.get("/").status_code == 200
    for method, path in [("post", "/api/plex/connect"), ("post", "/api/plex/disconnect"),
                         ("get", "/api/phone"), ("post", "/api/phone/enable"),
                         ("get", "/docs"), ("get", "/openapi.json")]:
        assert getattr(client, method)(path).status_code == 403, path


def test_phone_requests_with_another_host_are_refused(phone_app):
    client = phone_client()
    response = client.get("/pair", headers={"host": "evil.example:8766"})
    assert response.status_code == 421


def test_pc_listener_is_unaffected(phone_app):
    with TestClient(main.app) as client:
        assert client.get("/api/session").json() == {"phone": False}
        assert client.post("/api/phone/pair", json={"code": "123456"}).status_code == 404
        status = client.get("/api/phone").json()
        assert status["enabled"] is False and status["running"] is False
        assert client.post("/api/phone/code").status_code == 409


# --- the real extra listener ----------------------------------------------------


@pytest.mark.asyncio
async def test_listener_starts_serves_and_stops_without_taking_ctrl_c():
    phone_access = access()
    before = signal.getsignal(signal.SIGINT)
    await phone_access.enable(main.app, host="127.0.0.1")
    try:
        assert phone_access.running
        assert phone_access.url == f"http://127.0.0.1:{PHONE_PORT}/"
        assert signal.getsignal(signal.SIGINT) is before
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{PHONE_PORT}") as http:
            previous = main._phone
            main._phone = phone_access
            try:
                assert (await http.get("/api/plex/servers")).status_code == 401
                assert (await http.get("/pair")).status_code == 200
            finally:
                main._phone = previous
    finally:
        await phone_access.disable()
    assert not phone_access.running
    assert signal.getsignal(signal.SIGINT) is before
    with pytest.raises(httpx.ConnectError):
        async with httpx.AsyncClient() as http:
            await http.get(f"http://127.0.0.1:{PHONE_PORT}/pair")
