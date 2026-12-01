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

Optionally, a third listener can open on the PC's Tailscale address
(100.64.0.0/10), so a phone signed in to the same tailnet can reach the app
from anywhere. Tailscale encrypts that traffic end to end; nothing is opened
on the router. The same pairing rules apply. Browsers keep cookies per
address, so a phone pairs once per address.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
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


TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_DNS = "100.100.100.100"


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


def detect_tailscale_ip() -> str:
    """The PC's Tailscale IPv4 address. No packets are sent."""
    candidates: list[str] = []
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((TAILSCALE_DNS, 53))  # routed through Tailscale when it is running
        candidates.append(probe.getsockname()[0])
    with contextlib.suppress(OSError):
        candidates += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    for candidate in candidates:
        if ipaddress.ip_address(candidate) in TAILSCALE_NETWORK:
            return candidate
    raise PhoneAccessError(
        "Tailscale isn't running on this PC. Install it from tailscale.com, sign in, then try again."
    )


def is_phone_listener(scope: dict[str, Any]) -> bool:
    server = scope.get("server")
    return bool(server) and server[1] == PHONE_PORT


def phone_route_allowed(path: str) -> bool:
    if path in PHONE_ALLOWED_EXACT or path.startswith(PHONE_ALLOWED_PREFIXES):
        return True
    if path in {"/api/cycles", "/api/presets"}:
        return True
    parts = path.split("/")
    # Refreshing a cycle or preset is allowed from a phone; removing one is PC-only.
    if len(parts) == 5 and parts[1] == "api" and (parts[2], parts[4]) in {("cycles", "next"), ("presets", "run")}:
        return True
    # /api/plex/servers/{machine_identifier}/playlists
    return len(parts) == 6 and parts[1:4] == ["api", "plex", "servers"] and parts[5] == "playlists"


class _ListenerServer(uvicorn.Server):
    """A uvicorn server that leaves Ctrl+C handling to the main server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@dataclass
class _Listener:
    ip: str
    server: _ListenerServer
    task: asyncio.Task[None]


class PhoneAccess:
    def __init__(self, store_factory: Callable[[], Any]) -> None:
        self._store_factory = store_factory
        self.enabled = False
        self.tailscale = False
        self.lan_ip: str | None = None
        self.tailscale_ip: str | None = None
        self.error: str | None = None
        self.tailscale_error: str | None = None
        self.devices: list[PairedDevice] = []
        self._code: str | None = None
        self._code_expires = 0.0
        self._attempts = 0
        self._listeners: dict[str, _Listener] = {}
        self._loaded = False

    # --- persistence -------------------------------------------------------

    def load(self) -> None:
        if self._loaded:
            return
        raw = self._store_factory().get_secret(STORE_ACCOUNT)
        if raw:
            data = json.loads(raw)
            self.enabled = bool(data.get("enabled"))
            self.tailscale = bool(data.get("tailscale"))
            self.devices = [PairedDevice(**d) for d in data.get("devices", [])]
        self._loaded = True

    def _save(self) -> None:
        payload = {
            "enabled": self.enabled,
            "tailscale": self.tailscale,
            "devices": [asdict(d) for d in self.devices],
        }
        self._store_factory().set_secret(STORE_ACCOUNT, json.dumps(payload, separators=(",", ":")))

    # --- listener ----------------------------------------------------------

    def _listening(self, name: str) -> bool:
        listener = self._listeners.get(name)
        return listener is not None and listener.server.started and not listener.server.should_exit

    @property
    def running(self) -> bool:
        return self._listening("lan")

    @property
    def tailscale_running(self) -> bool:
        return self._listening("tailscale")

    @property
    def url(self) -> str | None:
        return f"http://{self.lan_ip}:{PHONE_PORT}/" if self.lan_ip else None

    @property
    def tailscale_url(self) -> str | None:
        return f"http://{self.tailscale_ip}:{PHONE_PORT}/" if self.tailscale_ip else None

    def host_allowed(self, host_header: str) -> bool:
        return any(
            ip is not None and host_header == f"{ip}:{PHONE_PORT}"
            for ip in (self.lan_ip, self.tailscale_ip)
        )

    async def _open(self, name: str, app: Any, ip: str) -> None:
        if self._listening(name):
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: refuse to share the port
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((ip, PHONE_PORT))
            sock.listen(64)
        except OSError as exc:
            raise PhoneAccessError(f"Couldn't open port {PHONE_PORT} on {ip}: {exc.strerror or exc}") from exc
        server = _ListenerServer(uvicorn.Config(app, lifespan="off", log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        for _ in range(50):
            if server.started or task.done():
                break
            await asyncio.sleep(0.05)
        self._listeners[name] = _Listener(ip, server, task)
        if not server.started:
            await self._close(name)
            raise PhoneAccessError(f"The phone listener on {ip} did not start")

    async def _close(self, name: str) -> None:
        listener = self._listeners.pop(name, None)
        if listener is None:
            return
        listener.server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(listener.task, timeout=5)

    async def _start_tailscale(self, app: Any, host: str | None) -> None:
        self.tailscale_error = None
        try:
            ip = host or detect_tailscale_ip()
            self.tailscale_ip = ip
            await self._open("tailscale", app, ip)
        except PhoneAccessError as exc:
            self.tailscale_ip = None
            self.tailscale_error = str(exc)
            raise

    async def start(self, app: Any, *, host: str | None = None, tailscale_host: str | None = None) -> None:
        """Open the home-network listener, and the Tailscale one if it is switched on."""
        if not self.running:
            self.error = None
            try:
                self.lan_ip = host or detect_lan_ip()
                await self._open("lan", app, self.lan_ip)
            except PhoneAccessError as exc:
                self.error = str(exc)
                raise
        if self.tailscale and not self.tailscale_running:
            with contextlib.suppress(PhoneAccessError):  # reported on the PC page
                await self._start_tailscale(app, tailscale_host)

    async def stop(self) -> None:
        for name in list(self._listeners):
            await self._close(name)
        self.lan_ip = self.tailscale_ip = None

    async def enable(self, app: Any, *, host: str | None = None, tailscale_host: str | None = None) -> None:
        self.load()
        await self.start(app, host=host, tailscale_host=tailscale_host)
        self.enabled = True
        self._save()
        self.new_code()

    async def disable(self) -> None:
        self.load()
        await self.stop()
        self.enabled = False
        self._code = None
        self._save()

    async def set_tailscale(self, app: Any, on: bool, *, host: str | None = None) -> None:
        """Switch the Tailscale listener on or off. Needs phone access to be on."""
        self.load()
        if on:
            if not self.running:
                raise PhoneAccessError("Turn on phone access first")
            await self._start_tailscale(app, host)
            self.tailscale = True
        else:
            await self._close("tailscale")
            self.tailscale, self.tailscale_ip, self.tailscale_error = False, None, None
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
            "tailscale": {
                "enabled": self.tailscale,
                "running": self.tailscale_running,
                "url": self.tailscale_url if self.tailscale_running else None,
                "error": self.tailscale_error,
            },
            "devices": [{"id": d.id, "name": d.name, "paired_at": d.paired_at} for d in self.devices],
        }
