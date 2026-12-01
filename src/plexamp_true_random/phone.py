"""Optional phone access over the home network.

Off by default. When switched on from the PC, a second listener opens on the
PC's home-network address (port 8766) serving the same app, so a phone on the
same Wi-Fi can create playlists. Every phone must pair once with a short code
shown on the PC; after that it carries a random session cookie.

Safeguards:

* The normal listener stays on 127.0.0.1 and is unchanged.
* Requests arriving on the phone listener may only reach an allowlist of
  pages and API routes (browse libraries, filters, create/replace playlists,
  job status). Plex sign-in, sign-out and phone-access management stay
  PC-only.
* Pairing codes are 6 digits, expire after 10 minutes and are cancelled after
  5 wrong attempts; a new code can only be made on the PC.
* Only a SHA-256 hash of each phone's session token is stored, in Windows
  Credential Manager next to the Plex tokens. At most 5 phones can be paired.
* The Host header must match the PC's network address, which blocks DNS
  rebinding from web pages the phone visits.

Traffic between phone and PC is plain HTTP on the home network. A paired
session can only create playlists; it never sees Plex tokens.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import socket
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

import uvicorn

PHONE_PORT = 8766
COOKIE_NAME = "ptr_phone"
CODE_TTL_SECONDS = 600
MAX_ATTEMPTS = 5
MAX_DEVICES = 5
STORE_ACCOUNT = "phone-access"

# Routes a paired phone may use. Everything else is PC-only.
PHONE_ALLOWED_EXACT = {"/", "/api/session", "/api/plex/servers", "/api/plex/playlists",
                       "/api/plex/playlists/active"}
PHONE_ALLOWED_PREFIXES = ("/static/", "/api/plex/libraries/", "/api/plex/playlists/jobs/")
PHONE_ALLOWED_SERVER_PLAYLISTS = "/playlists"  # /api/plex/servers/{id}/playlists
PHONE_PUBLIC = {"/pair", "/api/phone/pair"}


class PairingError(ValueError):
    """The pairing code is wrong, expired or used up."""


class PhoneAccessError(RuntimeError):
    """Phone access could not be switched on."""


@dataclass
class PairedDevice:
    id: str
    name: str
    paired_at: str
    token_hash: str


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def device_name(user_agent: str) -> str:
    ua = user_agent.lower()
    if "android" in ua:
        return "Android phone"
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    return "Phone"


def detect_lan_ip() -> str:
    """The PC's address on its default network. No packets are sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1; connect() on UDP only picks a route
        address = probe.getsockname()[0]
    if address.startswith("127.") or address == "0.0.0.0":
        raise PhoneAccessError("Couldn't find this PC's home-network address")
    return address


def is_phone_listener(scope: dict[str, Any]) -> bool:
    server = scope.get("server")
    return bool(server) and server[1] == PHONE_PORT


def phone_route_allowed(path: str) -> bool:
    if path in PHONE_ALLOWED_EXACT or path.startswith(PHONE_ALLOWED_PREFIXES):
        return True
    parts = path.split("/")
    # /api/plex/servers/{machine_identifier}/playlists
    return len(parts) == 6 and parts[1:4] == ["api", "plex", "servers"] and parts[5] == "playlists"


class _ListenerServer(uvicorn.Server):
    """A uvicorn server that leaves Ctrl+C handling to the main server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class PhoneAccess:
    def __init__(self, store_factory: Callable[[], Any]) -> None:
        self._store_factory = store_factory
        self.enabled = False
        self.lan_ip: str | None = None
        self.error: str | None = None
        self.devices: list[PairedDevice] = []
        self._code: str | None = None
        self._code_expires = 0.0
        self._attempts = 0
        self._server: _ListenerServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._loaded = False

    # --- persistence -------------------------------------------------------

    def load(self) -> None:
        if self._loaded:
            return
        raw = self._store_factory().get_secret(STORE_ACCOUNT)
        if raw:
            data = json.loads(raw)
            self.enabled = bool(data.get("enabled"))
            self.devices = [PairedDevice(**d) for d in data.get("devices", [])]
        self._loaded = True

    def _save(self) -> None:
        payload = {"enabled": self.enabled, "devices": [asdict(d) for d in self.devices]}
        self._store_factory().set_secret(STORE_ACCOUNT, json.dumps(payload, separators=(",", ":")))

    # --- listener ----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.started and not self._server.should_exit

    @property
    def url(self) -> str | None:
        return f"http://{self.lan_ip}:{PHONE_PORT}/" if self.lan_ip else None

    def host_allowed(self, host_header: str) -> bool:
        return self.lan_ip is not None and host_header == f"{self.lan_ip}:{PHONE_PORT}"

    async def start(self, app: Any, *, host: str | None = None) -> None:
        if self.running:
            return
        self.error = None
        try:
            self.lan_ip = host or detect_lan_ip()
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: refuse to share the port
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((self.lan_ip, PHONE_PORT))
            listener.listen(64)
        except OSError as exc:
            self.error = f"Couldn't open port {PHONE_PORT} on {self.lan_ip}: {exc.strerror or exc}"
            raise PhoneAccessError(self.error) from exc
        config = uvicorn.Config(app, lifespan="off", log_level="warning")
        self._server = _ListenerServer(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[listener]))
        for _ in range(50):
            if self._server.started or self._task.done():
                break
            await asyncio.sleep(0.05)
        if not self._server.started:
            self.error = "The phone listener did not start"
            await self.stop()
            raise PhoneAccessError(self.error)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, timeout=5)
        self._server = self._task = None

    async def enable(self, app: Any, *, host: str | None = None) -> None:
        self.load()
        await self.start(app, host=host)
        self.enabled = True
        self._save()
        self.new_code()

    async def disable(self) -> None:
        self.load()
        await self.stop()
        self.enabled = False
        self._code = None
        self._save()

    # --- pairing -----------------------------------------------------------

    def new_code(self) -> str:
        self._code = f"{secrets.randbelow(1_000_000):06d}"
        self._code_expires = time.monotonic() + CODE_TTL_SECONDS
        self._attempts = 0
        return self._code

    def code_status(self) -> tuple[str | None, int]:
        if self._code is None or time.monotonic() >= self._code_expires:
            return None, 0
        return self._code, int(self._code_expires - time.monotonic())

    def pair(self, code: str, user_agent: str) -> str:
        """Check a code from a phone. Returns a new session token on success."""
        self.load()
        current, _ = self.code_status()
        if current is None:
            raise PairingError("No pairing code is active. Make a new one on the PC.")
        entered = "".join(code.split())  # the PC shows codes as "123 456"
        if not secrets.compare_digest(entered, current):
            self._attempts += 1
            if self._attempts >= MAX_ATTEMPTS:
                self._code = None
                raise PairingError("Too many wrong codes. Make a new one on the PC.")
            raise PairingError("That code isn't right. Check the PC and try again.")
        if len(self.devices) >= MAX_DEVICES:
            raise PairingError(f"{MAX_DEVICES} phones are already paired. Remove one on the PC first.")
        token = secrets.token_urlsafe(32)
        self.devices.append(PairedDevice(
            id=secrets.token_hex(4),
            name=device_name(user_agent),
            paired_at=datetime.now(UTC).isoformat(timespec="minutes"),
            token_hash=hash_token(token),
        ))
        self._code = None  # one code pairs one phone
        self._save()
        return token

    def session_valid(self, token: str | None) -> bool:
        if not token:
            return False
        self.load()
        wanted = hash_token(token)
        return any(secrets.compare_digest(wanted, d.token_hash) for d in self.devices)

    def remove_device(self, device_id: str) -> bool:
        self.load()
        before = len(self.devices)
        self.devices = [d for d in self.devices if d.id != device_id]
        if len(self.devices) != before:
            self._save()
            return True
        return False

    def public(self) -> dict[str, Any]:
        code, expires_in = self.code_status()
        return {
            "enabled": self.enabled,
            "running": self.running,
            "url": self.url if self.running else None,
            "code": code,
            "code_expires_in": expires_in,
            "error": self.error,
            "devices": [{"id": d.id, "name": d.name, "paired_at": d.paired_at} for d in self.devices],
        }
