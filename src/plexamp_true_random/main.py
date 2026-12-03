"""Local FastAPI application and browser UI."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import pathlib
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import receipts
from .cycle import (
    MAX_CYCLE_SIZE,
    CycleStore,
    advance_cycle,
    default_data_dir,
    start_cycle,
)
from .dedupe import DedupeMode
from .phone import (
    COOKIE_NAME,
    PHONE_PUBLIC,
    PairingError,
    PhoneAccess,
    PhoneAccessError,
    is_phone_listener,
    phone_route_allowed,
)
from .playlist import (
    APP_MARKER,
    CoverageError,
    EmptyLibraryError,
    IncompleteReadError,
    PlaylistOptions,
    PlaylistVerificationError,
    Progress,
    create_shuffled_playlist,
)
from .plex.auth import PlexDeviceKey, PlexPin, PlexPinClient
from .plex.client import PlexClient, PlexError, PlexNotFoundError
from .plex.discovery import PlexServerResource, discover_servers, rank_connections
from .plex.filters import FilterError, FilterSchema, compile_filters
from .presets import PresetStore, new_preset, record_run, run_preset
from .receipts import ReceiptStore
from .secure_store import WindowsCredentialStore
from .writes import WriteJournal, WriteStore, resume_write


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Bring phone access back up if it was on when the app last ran.
    try:
        _phone.load()
        if _phone.enabled:
            await _phone.start(app)
    except (RuntimeError, PhoneAccessError):
        pass  # shown on the PC page; the normal app still starts
    yield
    await _phone.stop()


app = FastAPI(
    title="Plexamp True Random",
    description="Create unbiased, ordered randomized playlists for Plexamp.",
    version="0.1.0",
    lifespan=_lifespan,
)

_phone = PhoneAccess(lambda: _credential_store())


@app.middleware("http")
async def phone_guard(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Requests on the phone listener need a paired session and an allowed route."""
    if not is_phone_listener(request.scope):
        return await call_next(request)
    if not _phone.host_allowed(request.headers.get("host", "")):
        return JSONResponse({"detail": "Unexpected host"}, status_code=421)
    path = request.url.path
    if path in PHONE_PUBLIC or path.startswith("/static/"):  # styles/scripts hold nothing private
        return await call_next(request)
    if not phone_route_allowed(path):
        return JSONResponse({"detail": "Not available from a phone"}, status_code=403)
    try:
        paired = _phone.session_valid(request.cookies.get(COOKIE_NAME))
    except RuntimeError:
        paired = False
    if not paired:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "This phone isn't paired"}, status_code=401)
        return RedirectResponse("/pair", status_code=303)
    return await call_next(request)


app.mount("/static", StaticFiles(directory=pathlib.Path(__file__).with_name("static")), name="static")

_pending: dict[int, tuple[PlexPin, PlexDeviceKey]] = {}
_servers: dict[str, PlexServerResource] = {}
_store: WindowsCredentialStore | None = None


def _credential_store() -> WindowsCredentialStore:
    global _store
    if _store is None:
        _store = WindowsCredentialStore()
    return _store


def _server_summary(server: PlexServerResource) -> dict[str, Any]:
    return {
        "name": server.name,
        "machine_identifier": server.machine_identifier,
        "connections": [
            {"uri": c.uri, "local": c.local, "relay": c.relay, "protocol": c.protocol}
            for c in rank_connections(server.connections)
        ],
    }


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "plexamp-true-random"}


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return _HTML


@app.post("/api/plex/connect")
async def start_plex_connect() -> dict[str, str | int]:
    device_key = PlexDeviceKey.generate()
    async with PlexPinClient() as client:
        pin = await client.create_pin(device_key)
    _pending[pin.pin_id] = (pin, device_key)
    return {"pin_id": pin.pin_id, "code": pin.code, "auth_url": pin.auth_url}


@app.get("/api/plex/pin/{pin_id}")
async def poll_plex_pin(pin_id: int) -> dict[str, Any]:
    pending = _pending.get(pin_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="PIN expired or not found")
    pin, device_key = pending
    try:
        async with PlexPinClient() as client:
            status = await client.check_pin(pin, device_key)
        if not status.claimed or not status.auth_token:
            return {"status": "waiting"}

        store = _credential_store()
        store.set_secret("account-token", status.auth_token)
        store.set_secret(
            "device-private-key",
            base64.b64encode(device_key.private_bytes()).decode("ascii"),
        )
        discovered = await discover_servers(status.auth_token)
        _servers.clear()
        for server in discovered:
            _servers[server.machine_identifier] = server
            store.set_secret(f"server-token:{server.machine_identifier}", server.access_token)
        _pending.pop(pin_id, None)
        return {"status": "connected", "servers": [_server_summary(s) for s in discovered]}
    except (PlexError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/plex/servers")
async def list_plex_servers() -> dict[str, Any]:
    try:
        store = _credential_store()
        token = store.get_secret("account-token")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not token:
        return {"connected": False, "servers": []}
    try:
        discovered = await discover_servers(token)
    except PlexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    _servers.clear()
    for server in discovered:
        _servers[server.machine_identifier] = server
        store.set_secret(f"server-token:{server.machine_identifier}", server.access_token)
    return {"connected": True, "servers": [_server_summary(s) for s in discovered]}


@app.get("/api/plex/libraries/{machine_identifier}")
async def list_plex_libraries(machine_identifier: str) -> dict[str, Any]:
    server = _servers.get(machine_identifier)
    if server is None:
        raise HTTPException(status_code=404, detail="Server not discovered in this session; reconnect to Plex")
    token = _credential_store().get_secret(f"server-token:{machine_identifier}")
    if not token:
        raise HTTPException(status_code=401, detail="Server access token is not stored")

    last_error: Exception | None = None
    for connection in rank_connections(server.connections):
        try:
            async with PlexClient(connection.uri, token) as client:
                identity = await client.identity()
                if identity.machine_identifier != machine_identifier:
                    continue
                libraries = await client.libraries()
                return {
                    "server": server.name,
                    "machine_identifier": machine_identifier,
                    "connection": connection.uri,
                    "libraries": [asdict(library) for library in libraries],
                }
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next connection"
            last_error = exc
    reason = type(last_error).__name__ if last_error else "identity mismatch"
    raise HTTPException(status_code=502, detail=f"No advertised server connection succeeded ({reason})")


@dataclass
class _PlaylistJob:
    job_id: str
    title: str
    status: str = "running"  # running | done | failed
    stage: str = "starting"
    done: int = 0
    total: int | None = None
    error: str | None = None
    playlist_key: str | None = None
    track_count: int | None = None
    replaced: bool = False
    cycle_id: str | None = None
    cycle_position: int | None = None
    cycle_total: int | None = None
    cycle_number: int | None = None
    skipped: int = 0
    preset_id: str | None = None
    duplicates_skipped: int = 0
    kind: str = "playlist"  # playlist | cycle | resume | recheck
    receipt_id: str | None = None
    check_ok: bool | None = None
    check_message: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "task"}


_jobs: dict[str, _PlaylistJob] = {}
_cycles = CycleStore(default_data_dir())
_presets = PresetStore(default_data_dir())
_writes = WriteStore(default_data_dir())
_receipts = ReceiptStore(default_data_dir())


def _selection(library_key: str, tree: dict[str, Any] | None, dedupe: str | None,
               limit: int | None, description: str) -> dict[str, Any]:
    return {"library_key": library_key, "filters": tree if tree and tree.get("rules") else None,
            "repeats": dedupe, "sample_size": limit, "description": description}


def _save_receipt(job: _PlaylistJob, made: Any, *, machine_identifier: str, kind: str,
                  selection: dict[str, Any] | None, cover: dict[str, Any] | None = None) -> None:
    """Record a verified playlist. A receipt that can't be saved doesn't undo the playlist."""
    receipt = receipts.build(
        title=made.title, playlist_key=made.playlist_key, machine_identifier=machine_identifier,
        library_key=(selection or {}).get("library_key"), kind=kind, selection=selection or {},
        cover=cover if cover is not None else made.cover, order=made.order,
        readback_sha256=made.readback_sha256, positions_checked=made.positions_checked, labels=made.labels,
    )
    try:
        job.receipt_id = _receipts.save(receipt).id
    except OSError:
        job.receipt_id = None

_WRITING_STAGES = {"clearing", "creating", "verifying"}


def _unfinished_note(job: _PlaylistJob) -> str:
    """What a stop or failure left behind in Plex, in plain words."""
    if job.stage not in _WRITING_STAGES:
        return " Nothing was changed in Plex."
    if job.kind == "cycle":
        return " The cycle didn't move on: press Next on it to write this batch again."
    written = f"{job.done:,} of {job.total:,}" if job.total else "some"
    return (f" The playlist is unfinished ({written} tracks written)."
            " Finish it under Unfinished playlists, or remove the playlist in Plex.")


class PlaylistRequest(BaseModel):
    machine_identifier: str = Field(min_length=1, max_length=100)
    library_key: str = Field(pattern=r"^[0-9]+$", max_length=20)
    title: str = Field(default="", max_length=200)
    filters: dict[str, Any] | None = None
    limit: int | None = Field(default=None, ge=1, le=10_000_000)
    replace_playlist_key: str | None = Field(default=None, pattern=r"^[0-9]+$", max_length=20)
    cycle_size: int | None = Field(default=None, ge=1, le=MAX_CYCLE_SIZE)
    save_preset: bool = False
    dedupe: DedupeMode | None = None
    description: str = Field(default="", max_length=300)


class FilterCountRequest(BaseModel):
    filters: dict[str, Any] | None = None


MachineId = Annotated[str, Path(min_length=1, max_length=100)]
SectionKey = Annotated[str, Path(pattern=r"^[0-9]+$", max_length=20)]

_schemas: dict[tuple[str, str], FilterSchema] = {}
_choices: dict[tuple[str, str], list[dict[str, str]]] = {}


def _server_and_token(machine_identifier: str) -> tuple[PlexServerResource, str]:
    server = _servers.get(machine_identifier)
    if server is None:
        raise HTTPException(status_code=404, detail="Server not discovered in this session; reconnect to Plex")
    token = _credential_store().get_secret(f"server-token:{machine_identifier}")
    if not token:
        raise HTTPException(status_code=401, detail="Server access token is not stored")
    return server, token


async def _schema_for(client: PlexClient, machine_identifier: str, section_key: str) -> FilterSchema:
    cache_key = (machine_identifier, section_key)
    if cache_key not in _schemas:
        _schemas[cache_key] = await client.filter_schema(section_key)
    return _schemas[cache_key]


async def _open_verified_client(server: PlexServerResource, token: str) -> PlexClient:
    """Return an open client for the first advertised connection that is this server."""
    last_error: Exception | None = None
    for connection in rank_connections(server.connections):
        try:
            client = PlexClient(connection.uri, token)
        except ValueError as exc:
            last_error = exc
            continue
        try:
            identity = await client.identity()
            if identity.machine_identifier == server.machine_identifier:
                return client
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next connection"
            last_error = exc
        await client.aclose()
    reason = type(last_error).__name__ if last_error else "identity mismatch"
    raise PlexError(f"No advertised server connection succeeded ({reason})")


Work = Callable[[PlexClient, Callable[[Progress], None]], Awaitable[None]]


async def _run_job(
    job: _PlaylistJob, server: PlexServerResource, token: str, work: Work, *, filtered: bool
) -> None:
    """Run one playlist job, recording progress and outcome on ``job`` for the page."""

    def on_progress(progress: Progress) -> None:
        job.stage, job.done, job.total = progress.stage, progress.done, progress.total

    try:
        job.stage = "connecting"
        client = await _open_verified_client(server, token)
        async with client:
            await work(client, on_progress)
        job.status, job.stage = "done", "done"
    except asyncio.CancelledError:
        job.error = "Stopped." + _unfinished_note(job)  # before the stage is overwritten
        job.status, job.stage = "cancelled", "cancelled"
        raise
    except PlaylistVerificationError as exc:
        job.playlist_key = exc.playlist_key
        job.status = "failed"
        job.error = f"{exc}." + ("" if job.kind == "cycle" else " Try again under Unfinished playlists.")
    except EmptyLibraryError:
        job.status = "failed"
        job.error = "No tracks match these filters." if filtered else "This library has no tracks."
    except KeyError:
        job.status, job.error = "failed", "That cycle no longer exists on this PC."
    except CoverageError as exc:
        job.status, job.error = "failed", str(exc) + ". Nothing was changed in Plex."
    except IncompleteReadError as exc:
        job.status, job.error = "failed", str(exc) + " Nothing was changed in Plex."
    except (PlexError, ValueError) as exc:
        job.status, job.error = "failed", str(exc).rstrip(".") + "." + _unfinished_note(job)
    except Exception as exc:  # noqa: BLE001 - report any failure to the page instead of hanging
        job.status, job.error = "failed", f"Unexpected error ({type(exc).__name__})"


async def _compiled_filters(
    client: PlexClient, machine_identifier: str, library_key: str, tree: dict[str, Any] | None
) -> list[tuple[str, str]]:
    if not tree or not tree.get("rules"):
        return []
    return compile_filters(tree, await _schema_for(client, machine_identifier, library_key))


def _record_cycle(job: _PlaylistJob, result: Any) -> None:
    job.playlist_key, job.track_count = result.playlist.playlist_key, result.playlist.track_count
    job.title, job.skipped = result.playlist.title, result.skipped
    job.cycle_id, job.cycle_number = result.cycle.id, result.cycle.number
    job.cycle_position, job.cycle_total = result.cycle.position, len(result.cycle.order)


def _start_job(job: _PlaylistJob, server: PlexServerResource, token: str, work: Work, *, filtered: bool) -> None:
    _jobs[job.job_id] = job
    job.task = asyncio.create_task(_run_job(job, server, token, work, filtered=filtered))


def _ensure_idle() -> None:
    if any(job.status == "running" for job in _jobs.values()):
        raise HTTPException(status_code=409, detail="A playlist is already being created")


@app.post("/api/plex/playlists", status_code=202)
async def start_shuffled_playlist(request: PlaylistRequest) -> dict[str, Any]:
    _ensure_idle()
    if request.cycle_size and (request.limit or request.replace_playlist_key):
        raise HTTPException(
            status_code=422,
            detail="A rolling cycle can't be combined with a sample size or replacing",
        )
    if request.cycle_size and request.save_preset:
        raise HTTPException(status_code=422, detail="Rolling cycles are saved automatically")
    server, token = _server_and_token(request.machine_identifier)
    mid = server.machine_identifier
    title = request.title.strip() or f"True Random {date.today().isoformat()}"
    job = _PlaylistJob(job_id=secrets.token_urlsafe(8), title=title)
    filtered = bool(request.filters and request.filters.get("rules"))

    async def make_playlist(client: PlexClient, progress: Callable[[Progress], None]) -> None:
        filters = await _compiled_filters(client, mid, request.library_key, request.filters)
        if request.cycle_size:
            job.kind = "cycle"
            result = await start_cycle(
                client, _cycles, machine_identifier=mid, library_key=request.library_key,
                title=title, chunk_size=request.cycle_size, filters=filters,
                filters_tree=request.filters if filtered else None, dedupe=request.dedupe,
                on_progress=progress,
            )
            _record_cycle(job, result)
            return
        selection = _selection(request.library_key, request.filters, request.dedupe, request.limit,
                               request.description.strip())
        options = PlaylistOptions(
            filters=filters,
            limit=request.limit,
            replace_playlist_key=request.replace_playlist_key,
            dedupe=request.dedupe,
        )
        made = await create_shuffled_playlist(
            client, machine_identifier=mid, library_key=request.library_key,
            title=title, options=options, on_progress=progress,
            journal=WriteJournal(_writes, selection=selection),
        )
        _save_receipt(job, made, machine_identifier=mid, kind="sample" if request.limit else "full",
                      selection=selection)
        job.playlist_key, job.track_count = made.playlist_key, made.track_count
        job.title, job.replaced = made.title, bool(request.replace_playlist_key)
        job.duplicates_skipped = made.duplicates_skipped
        if request.save_preset:
            preset = new_preset(
                title=made.title, machine_identifier=mid, library_key=request.library_key,
                filters=request.filters if filtered else None, limit=request.limit,
                dedupe=request.dedupe, description=request.description.strip(),
            )
            job.preset_id = record_run(_presets, preset, made).id

    _start_job(job, server, token, make_playlist, filtered=filtered)
    return job.public()


@app.post("/api/plex/playlists/jobs/{job_id}/cancel")
async def cancel_playlist_job(job_id: str) -> dict[str, Any]:
    """Stop a running job. Tracks already written stay in Plex; nothing is deleted."""
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown playlist job")
    if job.status == "running" and job.task is not None:
        job.task.cancel()
        await asyncio.wait([job.task], timeout=5)
    return job.public()


@app.get("/api/unfinished")
def list_unfinished() -> list[dict[str, Any]]:
    """Playlist writes that were interrupted and can be finished."""
    return [pending.public() for pending in _writes.list()]


@app.post("/api/unfinished/{write_id}/resume", status_code=202)
async def resume_unfinished(write_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, Any]:
    """Finish writing an interrupted playlist in its intended order, then verify it."""
    _ensure_idle()
    try:
        pending = _writes.load(write_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That unfinished playlist is no longer listed") from exc
    server, token = _server_and_token(pending.machine_identifier)
    job = _PlaylistJob(job_id=secrets.token_urlsafe(8), title=pending.title,
                       replaced=pending.replacing, preset_id=pending.preset_id, kind="resume")

    async def finish(client: PlexClient, progress: Callable[[Progress], None]) -> None:
        done, made = await resume_write(client, _writes, write_id, on_progress=progress)
        job.playlist_key, job.track_count, job.title = made.playlist_key, made.track_count, made.title
        _save_receipt(job, made, machine_identifier=done.machine_identifier, kind="resumed",
                      selection=done.selection, cover=done.cover)
        if done.preset_id:
            try:
                record_run(_presets, _presets.load(done.preset_id), made)
            except KeyError:
                pass  # the preset was removed meanwhile; the playlist is still finished

    _start_job(job, server, token, finish, filtered=False)
    return job.public()


@app.delete("/api/unfinished/{write_id}")
def forget_unfinished(write_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, bool]:
    """Stop listing an unfinished playlist. Nothing in Plex is changed."""
    try:
        _writes.finish(write_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That unfinished playlist is no longer listed") from exc
    return {"removed": True}


ReceiptId = Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]


@app.get("/api/receipts")
def list_receipts() -> list[dict[str, Any]]:
    """The newest verification receipts, without their track lists."""
    return [summary.__dict__ for summary in _receipts.list()]


def _receipt(receipt_id: str) -> dict[str, Any]:
    try:
        return _receipts.load(receipt_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That receipt is no longer kept on this PC") from exc


@app.get("/api/receipts/{receipt_id}")
def download_receipt(receipt_id: ReceiptId) -> FileResponse:
    try:
        path = _receipts.path(receipt_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That receipt is no longer kept on this PC") from exc
    return FileResponse(path, media_type="application/json", filename=f"receipt-{receipt_id}.json")


@app.get("/api/receipts/{receipt_id}/csv")
def download_receipt_csv(receipt_id: ReceiptId) -> Response:
    text = receipts.csv_text(_receipt(receipt_id))
    return Response("\ufeff" + text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="playlist-order-{receipt_id}.csv"'})


@app.post("/api/receipts/{receipt_id}/recheck", status_code=202)
async def recheck_receipt(receipt_id: ReceiptId) -> dict[str, Any]:
    """Read the playlist back from Plex now and compare it with its receipt. Changes nothing."""
    _ensure_idle()
    receipt = _receipt(receipt_id)
    server, token = _server_and_token(receipt["playlist"]["server"])
    job = _PlaylistJob(job_id=secrets.token_urlsafe(8), title=receipt["playlist"]["title"],
                       kind="recheck", receipt_id=receipt_id, playlist_key=receipt["playlist"]["key"])

    async def check(client: PlexClient, progress: Callable[[Progress], None]) -> None:
        progress(Progress("verifying", 0, len(receipt["order"])))
        try:
            job.check_ok, job.check_message = await receipts.recheck(client, receipt)
        except PlexNotFoundError:
            job.check_ok, job.check_message = False, "The playlist no longer exists in Plex."

    _start_job(job, server, token, check, filtered=False)
    return job.public()


@app.get("/api/presets")
def list_presets() -> list[dict[str, Any]]:
    return [preset.public() for preset in _presets.list()]


@app.post("/api/presets/{preset_id}/run", status_code=202)
async def refresh_preset(preset_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, Any]:
    """Shuffle again with the preset's settings, replacing its playlist's tracks."""
    _ensure_idle()
    try:
        preset = _presets.load(preset_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That preset no longer exists on this PC") from exc
    server, token = _server_and_token(preset.machine_identifier)
    job = _PlaylistJob(job_id=secrets.token_urlsafe(8), title=preset.title, preset_id=preset.id)

    async def refresh(client: PlexClient, progress: Callable[[Progress], None]) -> None:
        async def filters() -> list[tuple[str, str]]:
            return await _compiled_filters(client, preset.machine_identifier, preset.library_key, preset.filters)

        selection = _selection(preset.library_key, preset.filters, preset.dedupe, preset.limit,
                               preset.description)
        saved, made = await run_preset(client, _presets, preset_id, filters=filters, on_progress=progress,
                                       journal=WriteJournal(_writes, preset_id, selection))
        _save_receipt(job, made, machine_identifier=preset.machine_identifier,
                      kind="sample" if preset.limit else "full", selection=selection)
        job.playlist_key, job.track_count, job.title = made.playlist_key, made.track_count, made.title
        job.replaced = saved.playlist_key == preset.playlist_key
        job.duplicates_skipped = made.duplicates_skipped

    _start_job(job, server, token, refresh, filtered=bool(preset.filters))
    return job.public()


@app.delete("/api/presets/{preset_id}")
def remove_preset(preset_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, bool]:
    """Forget a preset on this PC. Its playlist stays in Plex."""
    try:
        _presets.delete(preset_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That preset no longer exists on this PC") from exc
    return {"removed": True}


@app.get("/api/cycles")
def list_cycles() -> list[dict[str, Any]]:
    return [cycle.public() for cycle in _cycles.list()]


@app.post("/api/cycles/{cycle_id}/next", status_code=202)
async def next_cycle_batch(cycle_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, Any]:
    """Replace the cycle's playlist with its next batch of tracks."""
    _ensure_idle()
    try:
        cycle = _cycles.load(cycle_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That cycle no longer exists on this PC") from exc
    server, token = _server_and_token(cycle.machine_identifier)
    job = _PlaylistJob(job_id=secrets.token_urlsafe(8), title=cycle.title, replaced=True, kind="cycle")

    async def next_batch(client: PlexClient, progress: Callable[[Progress], None]) -> None:
        async def filters() -> list[tuple[str, str]]:
            return await _compiled_filters(client, cycle.machine_identifier, cycle.library_key, cycle.filters)

        _record_cycle(job, await advance_cycle(client, _cycles, cycle_id, filters=filters, on_progress=progress))

    _start_job(job, server, token, next_batch, filtered=bool(cycle.filters))
    return job.public()


@app.delete("/api/cycles/{cycle_id}")
def remove_cycle(cycle_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, bool]:
    """Forget a cycle on this PC. Its playlist stays in Plex."""
    try:
        _cycles.delete(cycle_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="That cycle no longer exists on this PC") from exc
    return {"removed": True}


@app.get("/api/plex/libraries/{machine_identifier}/{section_key}/filters")
async def library_filters(machine_identifier: MachineId, section_key: SectionKey) -> dict[str, Any]:
    """Track filter fields and operators supported by this library."""
    server, token = _server_and_token(machine_identifier)
    try:
        async with await _open_verified_client(server, token) as client:
            schema = await _schema_for(client, machine_identifier, section_key)
    except FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PlexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return schema.public()


@app.get("/api/plex/libraries/{machine_identifier}/{section_key}/choices")
async def filter_field_choices(
    machine_identifier: MachineId,
    section_key: SectionKey,
    field: Annotated[str, Query(min_length=1, max_length=100)],
) -> list[dict[str, str]]:
    """Possible values for a tag field, such as the library's genres."""
    server, token = _server_and_token(machine_identifier)
    try:
        async with await _open_verified_client(server, token) as client:
            schema = await _schema_for(client, machine_identifier, section_key)
            filter_field = schema.field(field)
            if filter_field is None or filter_field.choices_path is None:
                raise HTTPException(status_code=404, detail="This field has no list of values")
            cache_key = (machine_identifier, filter_field.choices_path)
            if cache_key not in _choices:
                pairs = await client.filter_choices(filter_field.choices_path)
                _choices[cache_key] = [{"key": k, "title": t} for k, t in pairs]
    except PlexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return _choices[cache_key]


@app.post("/api/plex/libraries/{machine_identifier}/{section_key}/count")
async def count_matching_tracks(
    machine_identifier: MachineId, section_key: SectionKey, request: FilterCountRequest
) -> dict[str, int]:
    server, token = _server_and_token(machine_identifier)
    try:
        async with await _open_verified_client(server, token) as client:
            schema = await _schema_for(client, machine_identifier, section_key)
            count = await client.count_tracks(section_key, compile_filters(request.filters, schema))
    except FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PlexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"count": count}


@app.get("/api/plex/servers/{machine_identifier}/playlists")
async def replaceable_playlists(machine_identifier: MachineId) -> list[dict[str, Any]]:
    """Ordinary audio playlists this app made, which it may replace."""
    server, token = _server_and_token(machine_identifier)
    try:
        async with await _open_verified_client(server, token) as client:
            playlists = await client.list_audio_playlists()
    except PlexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [
        {"key": p.rating_key, "title": p.title, "leaf_count": p.leaf_count}
        for p in playlists
        if not p.smart and p.summary.startswith(APP_MARKER)
    ]


@app.get("/api/session")
def session_info(request: Request) -> dict[str, bool]:
    return {"phone": is_phone_listener(request.scope)}


def _phone_state() -> dict[str, Any]:
    try:
        _phone.load()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _phone.public()


@app.get("/api/phone")
def phone_status() -> dict[str, Any]:
    return _phone_state()


@app.post("/api/phone/enable")
async def phone_enable() -> dict[str, Any]:
    try:
        await _phone.enable(app)
    except RuntimeError as exc:  # includes PhoneAccessError
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _phone_state()


@app.post("/api/phone/disable")
async def phone_disable() -> dict[str, Any]:
    try:
        await _phone.disable()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _phone_state()


class TailscaleRequest(BaseModel):
    enabled: bool


@app.post("/api/phone/tailscale")
async def phone_tailscale(body: TailscaleRequest) -> dict[str, Any]:
    try:
        await _phone.set_tailscale(app, body.enabled)
    except RuntimeError as exc:  # includes PhoneAccessError
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _phone_state()


@app.post("/api/phone/code")
def phone_new_code() -> dict[str, Any]:
    if not _phone.running:
        raise HTTPException(status_code=409, detail="Turn on phone access first")
    _phone.new_code()
    return _phone_state()


@app.delete("/api/phone/devices/{device_id}")
def phone_remove_device(device_id: Annotated[str, Path(pattern=r"^[0-9a-f]{8}$")]) -> dict[str, Any]:
    if not _phone.remove_device(device_id):
        raise HTTPException(status_code=404, detail="That phone isn't paired")
    return _phone_state()


class PairRequest(BaseModel):
    code: str = Field(min_length=1, max_length=12)


@app.post("/api/phone/pair")
def phone_pair(body: PairRequest, request: Request, response: Response) -> dict[str, bool]:
    if not is_phone_listener(request.scope):
        raise HTTPException(status_code=404, detail="Pair from your phone")
    try:
        token = _phone.pair(body.code, request.headers.get("user-agent", ""))
    except PairingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    response.set_cookie(
        COOKIE_NAME, token, max_age=365 * 24 * 3600, httponly=True, samesite="strict", path="/"
    )
    return {"paired": True}


@app.get("/pair", response_class=HTMLResponse)
def pair_page() -> str:
    return _PAIR_HTML


@app.get("/api/plex/playlists/active")
def active_playlist_job() -> dict[str, Any]:
    """Return the running playlist job, if any, so a reloaded page can reattach."""
    running = next((job for job in _jobs.values() if job.status == "running"), None)
    return {"job": running.public() if running else None}


@app.get("/api/plex/playlists/jobs/{job_id}")
def playlist_job_status(job_id: str) -> dict[str, Any]:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown playlist job")
    return job.public()


@app.post("/api/plex/disconnect")
def disconnect_plex() -> dict[str, str]:
    store = _credential_store()
    store.delete_secret("account-token")
    store.delete_secret("device-private-key")
    for machine_id in list(_servers):
        store.delete_secret(f"server-token:{machine_id}")
    _servers.clear()
    _pending.clear()
    return {"status": "disconnected"}


_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Plexamp True Random</title>
<script>
(function(){let t=null;try{t=localStorage.getItem('theme')}catch{}
const auto=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';
document.documentElement.dataset.theme=(t==='light'||t==='dark')?t:auto;
document.documentElement.dataset.themeChoice=(t==='light'||t==='dark')?t:'auto'})();
</script>
<link rel="stylesheet" href="/static/app.css">
</head>
<body>
<main class="shell">
<header class="topbar">
  <a class="brand" href="/" aria-label="Echolivity home"><span class="brand-mark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 14V10m4 8V6m4 12V4m4 14V8m4 6v-4"/></svg></span> ECHOLIVITY</a>
  <div class="top-meta"><span class="live-dot"></span> LOCAL AUDIO TOOL</div>
</header>
<section class="hero">
  <div><div class="eyebrow">A different kind of shuffle</div><h1>Your library.<br><em>Unpredictable.</em></h1>
  <p class="hero-copy">Give every track in your Plex music library a fair chance. Generate a genuinely randomized playlist, in a fixed order, ready for Plexamp.</p>
  <p class="hero-note">CRYPTOGRAPHIC RANDOMNESS&nbsp; / &nbsp;YOUR MUSIC&nbsp; / &nbsp;NO ALGORITHM</p></div>
  <div class="visual" aria-label="Abstract vinyl record illustration"><div class="orbit"></div><div class="disc"><div class="disc-label">TRUE<br>RANDOM</div></div><div class="visual-caption"><span>Fisher–Yates</span><strong>01 — INFINITE REPLAY</strong></div></div>
</section>
<div class="section-label">Get started <span> / </span> Your music, in a new order</div>
<div class="workspace">
<div class="column">
<section class="panel" id="step-connect" aria-labelledby="h-connect">
  <div class="panel-head"><div><div class="panel-kicker">01 / Authentication</div><h2 id="h-connect">Connect to Plex</h2></div><div class="theme" role="group" aria-label="Theme">
    <button type="button" data-theme-choice="auto">Auto</button><button type="button" data-theme-choice="light">Light</button><button type="button" data-theme-choice="dark">Dark</button>
  </div></div>
  <p class="panel-desc">Authorize securely through Plex. Your password never touches this app.</p>
  <p id="status" class="status" data-tone="idle" role="status" aria-live="polite">Checking for a saved Plex sign-in…</p>
  <div class="actions"><button id="connect">Connect your account <span aria-hidden="true">↗</span></button><button id="disconnect" class="secondary" hidden>Disconnect</button></div>
  <div id="pinbox" class="pinbox" hidden><p>Enter this code on the official Plex sign-in page</p><code id="pin" class="pin"></code>
    <a id="authorize" class="button" target="_blank" rel="noopener noreferrer">Continue to Plex ↗</a>
    <p class="hint"><span class="spinner" aria-hidden="true"></span>Waiting for approval. Keep this page open.</p></div>
</section>
<section class="panel" id="phone-panel" aria-labelledby="h-phone">
  <div class="panel-head"><div><div class="panel-kicker">03 / On your phone</div><h2 id="h-phone">Phone access</h2></div></div>
  <p class="panel-desc">Create playlists from your phone’s browser while it’s on the same Wi-Fi as this PC. Off until you switch it on.</p>
  <p id="phone-status" class="status" data-tone="idle" aria-live="polite">Checking…</p>
  <div class="actions"><button id="phone-toggle" class="secondary">Turn on phone access</button></div>
  <label id="ts-row" class="ts-row" hidden><input type="checkbox" id="ts-toggle"> <span>Also allow over <strong>Tailscale</strong>, from anywhere</span></label>
  <p id="ts-status" class="note" hidden></p>
  <div id="phone-pairing" class="pinbox" hidden>
    <p>On your phone, open</p><code id="phone-url" class="pin phone-url"></code>
    <div id="ts-url-box" hidden><p>or, from anywhere with Tailscale</p><code id="ts-url" class="pin phone-url"></code></div>
    <p>then enter this pairing code</p><code id="phone-code" class="pin"></code>
    <p id="phone-code-note" class="note"></p>
    <button id="phone-newcode" class="ghost small" type="button">New code</button>
  </div>
  <ul id="phone-devices" class="phone-devices"></ul>
  <p class="note">The first time, Windows may ask whether Python can use the network. Allow <strong>Private networks</strong> only.</p>
</section>
</div>
<section class="panel" aria-labelledby="h-servers">
  <div class="panel-head"><div><div class="panel-kicker">02 / Your collection</div><h2 id="h-servers">Choose a library</h2></div><button id="refresh" class="ghost" hidden>Refresh ↻</button></div>
  <p class="panel-desc">Select a Plex server, find your music library, and create its randomized playlist.</p>
  <div id="activejob" class="activejob" hidden aria-live="polite"><strong id="activejob-title"></strong><progress id="activejob-bar"></progress><p id="activejob-msg" class="job"></p><button id="activejob-stop" class="ghost small" type="button" hidden>Stop</button></div>
  <div id="unfinished" class="cycles" hidden></div>
  <div id="presets" class="cycles" hidden></div>
  <div id="cycles" class="cycles" hidden></div>
  <div id="receipts" class="cycles" hidden></div>
  <div id="servers" class="empty">Your available Plex servers will appear here after connecting.</div>
</section>
</div>
<div class="trust-note"><span class="trust-symbol" aria-hidden="true">i</span><span>Early preview. Verified on a real Plex server: a 244,514-track playlist was created and every position checked against the shuffle.</span></div>
<footer class="footer"><span><strong>ECHOLIVITY</strong> &nbsp; / &nbsp; PLEXAMP TRUE RANDOM</span><span>Runs locally · Credentials stay on this device</span></footer>
</main>

<script>
const $=s=>document.querySelector(s);
const systemLight=matchMedia('(prefers-color-scheme: light)');
function applyTheme(choice){
  const root=document.documentElement;
  root.dataset.themeChoice=choice;
  root.dataset.theme=choice==='auto'?(systemLight.matches?'light':'dark'):choice;
  document.querySelectorAll('[data-theme-choice]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.themeChoice===choice)));
  try{if(choice==='auto')localStorage.removeItem('theme');else localStorage.setItem('theme',choice)}catch{}
}
document.querySelectorAll('[data-theme-choice]').forEach(b=>{b.onclick=()=>applyTheme(b.dataset.themeChoice)});
systemLight.addEventListener('change',()=>{if(document.documentElement.dataset.themeChoice==='auto')applyTheme('auto')});
applyTheme(document.documentElement.dataset.themeChoice||'auto');
const statusEl=$('#status'),pinbox=$('#pinbox'),serversEl=$('#servers');
const connectBtn=$('#connect'),disconnectBtn=$('#disconnect'),refreshBtn=$('#refresh');
let pollTimer=null;

async function api(path,opts={}){
  const r=await fetch(path,{...opts,headers:{'Content-Type':'application/json',...(opts.headers||{})}});
  let d={};
  try{d=await r.json()}catch{}
  if(!r.ok)throw new Error(d.detail||('Request failed ('+r.status+')'));
  return d;
}
function say(text,tone='idle'){statusEl.textContent=text;statusEl.dataset.tone=tone}
function plural(n,one,many){return n+' '+(n===1?one:many)}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function stopPolling(){if(pollTimer){clearInterval(pollTimer);pollTimer=null}}
function setConnected(on){
  connectBtn.textContent=on?'Reconnect':'Connect to Plex';
  disconnectBtn.hidden=!on;refreshBtn.hidden=!on;
  $('#step-connect').classList.toggle('done',on);
}
function resetServers(){serversEl.className='empty';serversEl.textContent='Connect to Plex to see your servers.'}

function renderServers(servers){
  serversEl.replaceChildren();serversEl.className='';
  if(!servers.length){serversEl.className='empty';serversEl.textContent='No Plex Media Servers were found for this account.';return}
  servers.forEach(server=>{
    const row=el('div','server'),head=el('div','server-head'),info=el('div');
    const local=server.connections.filter(c=>c.local).length;
    info.append(el('strong',null,server.name),
      el('small',null,plural(server.connections.length,'connection','connections')+(local?' · '+local+' local':'')));
    const btn=el('button','secondary','Find music libraries');btn.dataset.lock='';
    const result=el('div','result');result.setAttribute('aria-live','polite');
    btn.onclick=async()=>{
      btn.disabled=true;result.className='result';result.textContent='Trying connections…';
      try{
        const data=await api('/api/plex/libraries/'+encodeURIComponent(server.machine_identifier));
        result.replaceChildren(el('p','via','Connected via '+data.connection));
        if(!data.libraries.length){result.append(el('p',null,'No music libraries on this server.'))}
        else{const ul=el('ul','libs');data.libraries.forEach(l=>ul.append(libraryItem(server,l)));result.append(ul)}
      }catch(e){result.className='result error';result.textContent=e.message}
      finally{btn.disabled=false}
    };
    head.append(info,btn);row.append(head,result);serversEl.append(row);
  });
}

const STAGES={starting:'Starting',connecting:'Connecting to your server',loading:'Loading tracks',
  shuffling:'Shuffling',checking:'Checking the tracks still exist',clearing:'Clearing the old playlist',creating:'Adding tracks to Plex',verifying:'Checking the order in Plex'};
function fmt(n){return Number(n).toLocaleString()}
function sleep(ms){return new Promise(r=>setTimeout(r,ms))}
function lockControls(on){
  document.querySelectorAll('[data-lock]').forEach(b=>{b.disabled=on});
  disconnectBtn.disabled=on;connectBtn.disabled=on;refreshBtn.disabled=on;
}
function describeJob(j){
  const label=STAGES[j.stage]||j.stage;
  if(j.stage==='loading'&&j.done)return label+'… '+fmt(j.done)+(j.total?' of '+fmt(j.total):' so far');
  if((j.stage==='creating'||j.stage==='verifying')&&j.total)return label+'… '+fmt(j.done)+' of '+fmt(j.total);
  return label+'…';
}
async function watchJob(id,bar,msg){
  for(;;){
    const j=await api('/api/plex/playlists/jobs/'+encodeURIComponent(id));
    if(j.status==='done'){
      bar.hidden=true;msg.className='job ok';
      if(j.kind==='recheck'){msg.className=j.check_ok?'job ok':'job error';msg.textContent=j.check_message;return true}
      if(j.receipt_id)loadReceipts();
      if(j.cycle_id){
        msg.textContent='Filled “'+j.title+'” with '+fmt(j.track_count)+' tracks in verified order. Cycle '+j.cycle_number+': '+
          fmt(j.cycle_position)+' of '+fmt(j.cycle_total)+' tracks used.'+(j.skipped?' Skipped '+fmt(j.skipped)+' deleted tracks.':'');
        loadCycles(j.cycle_id,msg.textContent);  // the list redraws, so pass the message on
      }else if(j.kind==='resume'){
        msg.textContent='Finished “'+j.title+'”: '+fmt(j.track_count)+' tracks in verified random order. Find it under Playlists in Plexamp.';
        loadUnfinished(msg.textContent);if(j.preset_id)loadPresets();
      }else{
        msg.textContent=(j.replaced?'Replaced the tracks in “':'Created “')+j.title+'” with '+fmt(j.track_count)+
          ' tracks in verified random order.'+(j.duplicates_skipped?' Left out '+fmt(j.duplicates_skipped)+' repeats.':'')+
          ' Find it under Playlists in Plexamp.'+(j.receipt_id?' Its verification receipt is under Receipts.':'');
        if(j.preset_id)loadPresets(j.preset_id,msg.textContent);
      }
      return true;
    }
    if(j.status==='cancelled'){bar.hidden=true;msg.className='job';msg.textContent=j.error||'Stopped.';loadUnfinished();return false}
    if(j.status==='failed'){bar.hidden=true;msg.className='job error';msg.textContent=j.error||'Playlist creation failed.';loadUnfinished();return}
    msg.textContent=describeJob(j);
    if((j.stage==='creating'||j.stage==='verifying')&&j.total){bar.max=j.total;bar.value=j.done}else{bar.removeAttribute('value')}
    await sleep(1000);
  }
}
function stopper(button,getId){
  button.hidden=false;button.disabled=false;
  button.onclick=async()=>{
    const id=getId();if(!id)return;button.disabled=true;
    try{await api('/api/plex/playlists/jobs/'+encodeURIComponent(id)+'/cancel',{method:'POST'})}catch(e){button.disabled=false}
  };
}
async function runJob(start,bar,msg,stop){
  let id=null;
  lockControls(true);msg.className='job';msg.textContent='Starting…';bar.hidden=false;bar.removeAttribute('value');
  stopper(stop,()=>id);
  try{const job=await start();id=job.job_id;return await watchJob(id,bar,msg)}
  catch(e){bar.hidden=true;msg.className='job error';msg.textContent=e.message;return false}
  finally{lockControls(false);stop.hidden=true}
}
let showAllReceipts=false;
async function loadReceipts(){
  const box=$('#receipts');let list=[];
  try{list=await api('/api/receipts')}catch{return}
  box.replaceChildren();box.hidden=!list.length;
  if(!list.length)return;
  box.append(el('p','section-title','Receipts'),
    el('p','note','A receipt is saved for every verified playlist: what was eligible, the checks that passed, fingerprints and the full order. Check again reads the playlist from Plex now and compares it with the receipt; it changes nothing.'));
  const kinds={full:'every matching track',sample:'random sample',resumed:'finished after an interruption'};
  (showAllReceipts?list:list.slice(0,5)).forEach(r=>{
    const row=el('div','cycle'),head=el('div','cycle-head'),info=el('div');
    info.append(el('strong',null,r.title),
      el('p','cycle-meta',new Date(r.created_at).toLocaleString()+' · '+fmt(r.track_count)+' tracks · '+(kinds[r.kind]||r.kind)),
      el('p','cycle-meta',r.all_checks_passed?'✓ All checks passed':'✗ A check failed: see the receipt'));
    const acts=el('div','cycle-acts');
    const again=el('button','secondary small','Check again');again.type='button';again.dataset.lock='';
    const stop=el('button','ghost small','Stop');stop.type='button';stop.hidden=true;
    const json=el('a','ghost small button','Receipt');json.href='/api/receipts/'+encodeURIComponent(r.id);json.download='';
    const csv=el('a','ghost small button','Order (CSV)');csv.href='/api/receipts/'+encodeURIComponent(r.id)+'/csv';
    acts.append(again,stop,json,csv);head.append(info,acts);
    const bar=el('progress');bar.hidden=true;
    const msg=el('p','job');msg.setAttribute('aria-live','polite');
    again.onclick=()=>runJob(()=>api('/api/receipts/'+encodeURIComponent(r.id)+'/recheck',{method:'POST'}),bar,msg,stop);
    row.append(head,bar,msg);box.append(row);
  });
  if(list.length>5){
    const more=el('button','ghost small',showAllReceipts?'Show fewer':'Show all '+list.length);more.type='button';
    more.onclick=()=>{showAllReceipts=!showAllReceipts;loadReceipts()};box.append(more);
  }
}
async function loadUnfinished(flashText){
  const box=$('#unfinished');let list=[];
  try{list=await api('/api/unfinished')}catch{return}
  box.replaceChildren();box.hidden=!list.length&&!flashText;
  if(box.hidden)return;
  box.append(el('p','section-title','Unfinished playlists'));
  if(flashText)box.append(el('p','job ok',flashText));
  if(list.length)box.append(el('p','note','These were interrupted before every track was written. Finish writes the rest in the same shuffled order, then checks every position.'));
  list.forEach(w=>{
    const row=el('div','cycle'),head=el('div','cycle-head'),info=el('div');
    info.append(el('strong',null,w.title),el('p','cycle-meta',fmt(w.track_count)+' tracks'+(w.replacing?' · replacing an existing playlist':'')+
      ' · started '+new Date(w.created_at).toLocaleString()));
    const acts=el('div','cycle-acts');
    const run=el('button','secondary small','Finish');run.type='button';run.dataset.lock='';
    const stop=el('button','ghost small','Stop');stop.type='button';stop.hidden=true;
    const forget=el('button','ghost small','Forget');forget.type='button';forget.dataset.lock='';
    acts.append(run,stop,forget);head.append(info,acts);
    const bar=el('progress');bar.hidden=true;
    const msg=el('p','job');msg.setAttribute('aria-live','polite');
    run.onclick=()=>runJob(()=>api('/api/unfinished/'+encodeURIComponent(w.id)+'/resume',{method:'POST'}),bar,msg,stop);
    forget.onclick=async()=>{
      if(!confirm('Stop listing “'+w.title+'”? Whatever was written stays in Plex as it is.'))return;
      try{await api('/api/unfinished/'+encodeURIComponent(w.id),{method:'DELETE'});loadUnfinished()}catch(e){msg.className='job error';msg.textContent=e.message}
    };
    row.append(head,bar,msg);box.append(row);
  });
}
async function loadPresets(flashId,flashText){
  const box=$('#presets');let list=[];
  try{list=await api('/api/presets')}catch{return}
  box.replaceChildren();box.hidden=!list.length;
  if(!list.length)return;
  box.append(el('p','section-title','Presets'));
  list.forEach(p=>{
    const row=el('div','cycle'),head=el('div','cycle-head'),info=el('div');
    const when=p.last_run_at?'Refreshed '+new Date(p.last_run_at).toLocaleString()+(p.last_track_count!=null?' · '+fmt(p.last_track_count)+' tracks':''):'Not run yet';
    info.append(el('strong',null,p.title),el('p','cycle-meta',p.description||'All tracks'),el('p','cycle-meta',when));
    const acts=el('div','cycle-acts');
    const run=el('button','secondary small','Refresh');run.type='button';run.dataset.lock='';
    const stop=el('button','ghost small','Stop');stop.type='button';stop.hidden=true;
    const remove=el('button','ghost small preset-remove','Remove');remove.type='button';remove.dataset.lock='';
    acts.append(run,stop,remove);head.append(info,acts);
    const bar=el('progress');bar.hidden=true;
    const msg=el('p','job');msg.setAttribute('aria-live','polite');
    if(p.id===flashId){msg.className='job ok';msg.textContent=flashText}
    run.onclick=()=>runJob(()=>api('/api/presets/'+encodeURIComponent(p.id)+'/run',{method:'POST'}),bar,msg,stop);
    remove.onclick=async()=>{
      if(!confirm('Forget the preset “'+p.title+'” on this PC? Its playlist stays in Plex.'))return;
      try{await api('/api/presets/'+encodeURIComponent(p.id),{method:'DELETE'});loadPresets()}catch(e){msg.className='job error';msg.textContent=e.message}
    };
    row.append(head,bar,msg);box.append(row);
  });
}
async function loadCycles(flashId,flashText){
  const box=$('#cycles');let list=[];
  try{list=await api('/api/cycles')}catch{return}
  box.replaceChildren();box.hidden=!list.length;
  if(!list.length)return;
  box.append(el('p','section-title','Rolling cycles'));
  list.forEach(c=>{
    const row=el('div','cycle'),head=el('div','cycle-head'),info=el('div');
    info.append(el('strong',null,c.title),
      el('p','cycle-meta','Cycle '+c.number+' · '+fmt(c.position)+' of '+fmt(c.total)+' tracks used'+(c.filtered?' · filtered':'')));
    const acts=el('div','cycle-acts');
    const next=el('button','secondary small','Next '+fmt(c.chunk_size));next.type='button';next.dataset.lock='';
    const remove=el('button','ghost small cycle-remove','Remove');remove.type='button';remove.dataset.lock='';
    const stop=el('button','ghost small','Stop');stop.type='button';stop.hidden=true;
    acts.append(next,stop,remove);head.append(info,acts);
    const meter=el('progress','cycle-meter');meter.max=Math.max(1,c.total);meter.value=c.position;
    const bar=el('progress');bar.hidden=true;
    const msg=el('p','job');msg.setAttribute('aria-live','polite');
    if(c.id===flashId){msg.className='job ok';msg.textContent=flashText}
    next.onclick=()=>runJob(()=>api('/api/cycles/'+encodeURIComponent(c.id)+'/next',{method:'POST'}),bar,msg,stop);
    remove.onclick=async()=>{
      if(!confirm('Forget the cycle “'+c.title+'” on this PC? Its playlist stays in Plex.'))return;
      try{await api('/api/cycles/'+encodeURIComponent(c.id),{method:'DELETE'});loadCycles()}catch(e){msg.className='job error';msg.textContent=e.message}
    };
    row.append(head,meter,bar,msg);box.append(row);
  });
}
const schemaCache={},choiceCache={};
const FIELD_GROUPS={track:'Track',album:'Album',artist:'Artist'};
let uid=0;
function libPath(server,lib){return '/api/plex/libraries/'+encodeURIComponent(server.machine_identifier)+'/'+encodeURIComponent(lib.key)}
function cached(cache,key,load){return cache[key]||(cache[key]=load().catch(e=>{delete cache[key];throw e}))}
function schemaFor(server,lib){return cached(schemaCache,server.machine_identifier+'/'+lib.key,()=>api(libPath(server,lib)+'/filters'))}
function choicesFor(server,lib,field){
  return cached(choiceCache,server.machine_identifier+'/'+lib.key+'/'+field,
    ()=>api(libPath(server,lib)+'/choices?field='+encodeURIComponent(field)));
}
function opt(value,text){const o=el('option',null,text);o.value=value;return o}
function numInput(placeholder){const i=el('input');i.type='number';i.step='any';if(placeholder)i.placeholder=placeholder;return i}
function textInput(placeholder){const i=el('input');i.type='text';if(placeholder)i.placeholder=placeholder;return i}
function required(input,field){if(!input.value.trim())throw new Error(field.title+' needs a value')}
function radio(name,value,checked,text){
  const label=el('label','choice'),input=el('input');
  input.type='radio';input.name=name;input.value=value;input.checked=checked;
  label.append(input,document.createTextNode(text));
  return {label,input};
}

function valueInput(ctx,field){
  const box=el('span','value');let get;
  if(field.type==='tag'){
    const select=el('select');select.setAttribute('aria-label',field.title);select.disabled=true;
    const placeholder=opt('','Loading '+field.title.toLowerCase()+'…');placeholder.disabled=true;placeholder.selected=true;
    select.append(placeholder);
    let failed=false;
    choicesFor(ctx.server,ctx.lib,field.key).then(c=>{
      const sorted=[...c].sort((a,b)=>a.title.localeCompare(b.title,undefined,{sensitivity:'base'}));
      placeholder.textContent=sorted.length?'Choose…':'No values in this library';
      select.replaceChildren(placeholder,...sorted.map(x=>opt(x.key,x.title)));
      select.disabled=!sorted.length;
    }).catch(()=>{failed=true;placeholder.textContent='Couldn’t load values'});
    box.append(select);
    get=()=>{
      if(failed)throw new Error('The values for '+field.title+' couldn’t be loaded. Try another field or Refresh.');
      if(!select.value)throw new Error('Choose a value for '+field.title);
      return select.value;
    };
  }else if(field.type==='boolean'){
    const select=el('select');select.append(opt('1','yes'),opt('0','no'));box.append(select);get=()=>select.value;
  }else if(field.type==='integer'&&field.sub_type==='rating'){
    const select=el('select');
    for(let n=1;n<=5;n++)select.append(opt(String(n*2),n+(n===1?' star':' stars')));
    box.append(select);get=()=>select.value;
  }else if(field.type==='integer'&&/duration$/i.test(field.key)){
    const input=numInput('minutes');box.append(input);
    get=()=>{required(input,field);return String(Math.round(Number(input.value)*60000))};
  }else if(field.type==='integer'){
    const input=numInput('');box.append(input);get=()=>{required(input,field);return input.value.trim()};
  }else{
    const input=textInput(field.type==='date'?'2024-05-31 or 30d':'');
    if(field.type==='date')input.title='A date (YYYY-MM-DD), or a period such as 30d, 6mon or 2y';
    box.append(input);get=()=>{required(input,field);return input.value.trim()};
  }
  box.querySelectorAll('input,select').forEach(x=>{if(!x.getAttribute('aria-label'))x.setAttribute('aria-label',field.title)});
  const control=box.querySelector('select,input');
  const text=()=>control.tagName==='SELECT'?(control.selectedOptions[0]||{}).textContent||'':
    control.value.trim()+(/duration$/i.test(field.key)?' min':'');
  return {box,get,text};
}

function ruleRow(ctx){
  const row=el('div','rule'),fieldSel=el('select'),opSel=el('select');
  fieldSel.setAttribute('aria-label','Field');opSel.setAttribute('aria-label','Condition');
  const grouped={};
  ctx.schema.fields.forEach(f=>{const g=FIELD_GROUPS[f.key.split('.')[0]]||'Other';(grouped[g]=grouped[g]||[]).push(f)});
  Object.keys(grouped).forEach(g=>{const og=el('optgroup');og.label=g;grouped[g].forEach(f=>og.append(opt(f.key,f.title)));fieldSel.append(og)});
  const remove=el('button','ghost small icon','×');remove.type='button';remove.setAttribute('aria-label','Remove rule');
  row.append(fieldSel,opSel,remove);
  let value=null;
  function render(){
    const field=ctx.schema.fields.find(f=>f.key===fieldSel.value);
    opSel.replaceChildren(...(ctx.schema.operators[field.type]||[]).map(o=>opt(o.key,o.title)));
    const next=valueInput(ctx,field);
    if(value)value.box.replaceWith(next.box);else row.insertBefore(next.box,remove);
    value=next;
  }
  fieldSel.onchange=render;remove.onclick=()=>row.remove();
  render();
  row.getTree=()=>({field:fieldSel.value,operator:opSel.value,values:[value.get()]});
  row.describe=()=>[(fieldSel.selectedOptions[0]||{}).textContent,(opSel.selectedOptions[0]||{}).textContent,value.text()].join(' ');
  return row;
}

function groupBox(ctx,nested){
  const box=el('div',nested?'group nested':'group'),head=el('div','group-head');
  const match=el('select');match.append(opt('all','all'),opt('any','any'));match.setAttribute('aria-label','Match');
  head.append(el('span',null,'Match'),match,el('span',null,nested?'of the rules in this group':'of these rules'));
  const rules=el('div','rules'),acts=el('div','inline-actions');
  const addRule=el('button','secondary small','+ Rule');addRule.type='button';
  addRule.onclick=()=>rules.append(ruleRow(ctx));
  acts.append(addRule);
  if(nested){
    const drop=el('button','ghost small','Remove group');drop.type='button';drop.onclick=()=>box.remove();acts.append(drop);
  }else{
    const addGroup=el('button','secondary small','+ Group');addGroup.type='button';
    addGroup.onclick=()=>{const g=groupBox(ctx,true);rules.append(g);g.addRule()};
    acts.append(addGroup);
  }
  box.append(head,rules,acts);
  box.addRule=()=>addRule.click();
  box.getTree=()=>({match:match.value,rules:[...rules.children].map(c=>c.getTree()).filter(t=>!t.rules||t.rules.length)});
  box.describe=()=>{
    const parts=[...rules.children].map(c=>c.describe()).filter(Boolean);
    const joined=parts.join(match.value==='all'?' and ':' or ');
    return nested&&parts.length>1?'('+joined+')':joined;
  };
  return box;
}

function libraryItem(server,lib){
  const li=el('li','lib'),row=el('div','lib-row');
  const open=el('button','secondary small','Create shuffled playlist');open.dataset.lock='';
  row.append(el('span','lib-name',lib.title),open);
  const panel=el('div','create');panel.hidden=true;
  const form=el('div','form');

  // Filters
  const filtersBox=el('div','opts');filtersBox.append(el('p','note','Loading filters…'));
  let top=null;
  const treeOrNull=()=>{if(!top)return null;const t=top.getTree();return t.rules.length?t:null};
  const countBtn=el('button','ghost small','Count matching tracks'),countOut=el('span','note');countBtn.type='button';
  countBtn.onclick=async()=>{
    countOut.className='note';countOut.textContent='Counting…';
    try{
      const r=await api(libPath(server,lib)+'/count',{method:'POST',body:JSON.stringify({filters:treeOrNull()})});
      countOut.textContent=fmt(r.count)+(r.count===1?' track matches':' tracks match');
    }catch(e){countOut.className='note error';countOut.textContent=e.message}
  };
  const countRow=el('div','inline-actions');countRow.append(countBtn,countOut);

  // Size
  const sizeName='size'+(++uid),allR=radio(sizeName,'all',true,'All matching tracks');
  const sampleR=radio(sizeName,'sample',false,'A random sample of');
  const sizeIn=numInput('');sizeIn.value='1000';sizeIn.min='1';sizeIn.step='1';sizeIn.setAttribute('aria-label','Number of tracks');
  sizeIn.onfocus=()=>{sampleR.input.checked=true};
  sampleR.label.append(sizeIn,document.createTextNode('tracks'));
  const cycleR=radio(sizeName,'cycle',false,'A rolling cycle of');
  const cycleIn=numInput('');cycleIn.value='1000';cycleIn.min='1';cycleIn.max='50000';cycleIn.step='1';cycleIn.setAttribute('aria-label','Tracks per batch');
  cycleIn.onfocus=()=>{cycleR.input.checked=true;cycleR.input.dispatchEvent(new Event('change'))};
  cycleR.label.append(cycleIn,document.createTextNode('tracks at a time'));
  const cycleNote=el('p','note','Every matching track is used once before any repeats. Each refresh fills the same playlist with the next batch. Replacing isn’t available for cycles.');
  cycleNote.hidden=true;
  const sizeBox=el('div','opts');sizeBox.append(allR.label,sampleR.label,cycleR.label,cycleNote);

  // Repeats
  const dupSel=el('select');dupSel.setAttribute('aria-label','Repeats');
  dupSel.append(opt('','Keep every track'),opt('exact','Skip duplicate songs (same title and artist)'),
    opt('versions','Also skip other versions (live, remastered, remixes)'),
    opt('artist','One song per artist'));
  const dupNotes={exact:'When a song appears more than once, one copy is kept at random. The order stays fully random.',
    versions:'When a song appears more than once, one copy is kept at random. The order stays fully random.',
    artist:'Each artist appears once, with one of their songs picked at random. The order stays fully random. Tracks without a known artist, or credited to Various Artists, are all kept.'};
  const dupNote=el('p','note','');
  dupNote.hidden=true;dupSel.onchange=()=>{dupNote.hidden=!dupSel.value;dupNote.textContent=dupNotes[dupSel.value]||''};
  const dupBox=el('div','opts');dupBox.append(dupSel,dupNote);

  // Target playlist
  const go=el('button',null,'Create playlist'),cancel=el('button','ghost','Cancel'),acts=el('div','actions');
  const targetName='target'+(++uid),newR=radio(targetName,'new',true,'Create a new playlist');
  const replaceR=radio(targetName,'replace',false,'Replace a playlist made by this app');
  const nameLabel=el('label',null,'Playlist name'),input=textInput('');input.maxLength=200;
  input.value='True Random · '+lib.title+' · '+new Date().toLocaleDateString();nameLabel.append(input);
  const replaceSel=el('select');replaceSel.hidden=true;replaceSel.setAttribute('aria-label','Playlist to replace');
  const replaceNote=el('p','note','It keeps its name, and Plexamp pins and downloads keep pointing to it.');replaceNote.hidden=true;
  newR.input.onchange=()=>{replaceSel.hidden=replaceNote.hidden=true;nameLabel.hidden=false;go.textContent='Create playlist'};
  replaceR.input.onchange=async()=>{
    nameLabel.hidden=true;go.textContent='Replace playlist';replaceSel.hidden=replaceNote.hidden=false;replaceSel.replaceChildren(opt('','Loading…'));
    try{
      const lists=await api('/api/plex/servers/'+encodeURIComponent(server.machine_identifier)+'/playlists');
      replaceSel.replaceChildren(...(lists.length?lists.map(x=>opt(x.key,x.title+' ('+fmt(x.leaf_count||0)+' tracks)'))
        :[opt('','No playlists made by this app yet')]));
    }catch(e){replaceSel.replaceChildren(opt('',e.message))}
  };
  const syncCycle=()=>{
    const on=cycleR.input.checked;cycleNote.hidden=!on;
    replaceR.input.disabled=on;if(on&&replaceR.input.checked){newR.input.checked=true;newR.input.onchange()}
    saveBox.disabled=on;if(on)saveBox.checked=false;
  };
  [allR,sampleR,cycleR].forEach(r=>r.input.addEventListener('change',syncCycle));
  const saveLabel=el('label','choice'),saveBox=el('input');saveBox.type='checkbox';
  saveLabel.append(saveBox,document.createTextNode('Save these settings as a preset you can refresh in one tap'));
  const targetBox=el('div','opts');targetBox.append(newR.label,nameLabel,replaceR.label,replaceSel,replaceNote,saveLabel);

  form.append(el('p','section-title','Filters'),filtersBox,el('p','section-title','How many'),sizeBox,
    el('p','section-title','Repeats'),dupBox,
    el('p','section-title','Playlist'),targetBox);

  const stop=el('button','ghost','Stop');stop.type='button';stop.hidden=true;
  acts.append(go,stop,cancel);
  const bar=el('progress');bar.hidden=true;
  const msg=el('p','job');msg.setAttribute('aria-live','polite');
  panel.append(form,acts,bar,msg);

  open.onclick=()=>{
    panel.hidden=false;open.hidden=true;
    if(top)return;
    schemaFor(server,lib).then(schema=>{
      top=groupBox({server,lib,schema},false);
      filtersBox.replaceChildren(top,el('p','note','With no rules, every track in the library is included.'),countRow);
    }).catch(e=>{
      filtersBox.replaceChildren(el('p','note error','Couldn’t load filters: '+e.message+'. You can still shuffle the whole library.'));
    });
  };
  cancel.onclick=()=>{panel.hidden=true;open.hidden=false;go.hidden=false;cancel.textContent='Cancel';msg.textContent=''};
  go.onclick=async()=>{
    let body;
    try{
      const replacing=replaceR.input.checked;
      if(replacing&&!replaceSel.value)throw new Error('Choose a playlist to replace');
      const limit=sampleR.input.checked?parseInt(sizeIn.value,10):null;
      if(sampleR.input.checked&&!(limit>=1))throw new Error('Enter how many tracks to pick');
      const cycling=cycleR.input.checked,size=parseInt(cycleIn.value,10);
      if(cycling&&!(size>=1&&size<=50000))throw new Error('A cycle batch must be between 1 and 50,000 tracks');
      body={machine_identifier:server.machine_identifier,library_key:lib.key,title:input.value,filters:treeOrNull(),
        limit,
        replace_playlist_key:replacing?replaceSel.value:null,cycle_size:cycling?size:null,
        save_preset:saveBox.checked&&!cycling,description:'',dedupe:dupSel.value||null};
      if(body.save_preset){
        const rulesText=top?top.describe():'';
        body.description=[rulesText||'All tracks',limit?fmt(limit)+' tracks':'',
          dupSel.value==='exact'?'duplicates skipped':dupSel.value==='versions'?'duplicates and versions skipped':
          dupSel.value==='artist'?'one song per artist':''
        ].filter(Boolean).join(' · ').slice(0,300);
      }
      if(replacing&&!confirm('Replace every track in '+replaceSel.selectedOptions[0].textContent+'? This can’t be undone.'))return;
    }catch(e){msg.className='job error';msg.textContent=e.message;return}
    form.inert=true;go.disabled=true;cancel.hidden=true;
    const ok=await runJob(()=>api('/api/plex/playlists',{method:'POST',body:JSON.stringify(body)}),bar,msg,stop);
    if(ok){go.hidden=true;cancel.textContent='Close'}
    form.inert=false;go.disabled=false;cancel.hidden=false;
  };
  li.append(row,panel);
  return li;
}

async function reattachJob(){
  let active;
  try{active=(await api('/api/plex/playlists/active')).job}catch{return}
  if(!active)return;
  const box=$('#activejob'),bar=$('#activejob-bar'),msg=$('#activejob-msg');
  $('#activejob-title').textContent='Creating “'+active.title+'”';
  box.hidden=false;bar.hidden=false;msg.className='job';msg.textContent=describeJob(active);
  lockControls(true);stopper($('#activejob-stop'),()=>active.job_id);
  try{await watchJob(active.job_id,bar,msg)}
  catch(e){bar.hidden=true;msg.className='job error';msg.textContent=e.message}
  finally{lockControls(false);$('#activejob-stop').hidden=true}
}

async function loadServers(){
  try{
    const d=await api('/api/plex/servers');
    if(d.connected){setConnected(true);say('Plex account connected.','ok');renderServers(d.servers||[]);loadUnfinished();loadPresets();loadCycles();loadReceipts();reattachJob()}
    else{setConnected(false);say('Sign in with your Plex account to continue.')}
  }catch(e){say('Couldn’t load your saved Plex sign-in: '+e.message,'error')}
}

connectBtn.onclick=async()=>{
  stopPolling();connectBtn.disabled=true;
  try{
    say('Creating a secure Plex sign-in request…','busy');
    const d=await api('/api/plex/connect',{method:'POST'});
    $('#pin').textContent=d.code;$('#authorize').href=d.auth_url;pinbox.hidden=false;
    say('Waiting for you to approve in Plex…','busy');
    pollTimer=setInterval(async()=>{
      try{
        const p=await api('/api/plex/pin/'+d.pin_id);
        if(p.status==='connected'){stopPolling();pinbox.hidden=true;setConnected(true);say('Plex account connected.','ok');renderServers(p.servers||[])}
      }catch(e){stopPolling();pinbox.hidden=true;say(e.message,'error')}
    },2500);
  }catch(e){say(e.message,'error')}
  finally{connectBtn.disabled=false}
};

disconnectBtn.onclick=async()=>{
  if(!confirm('Disconnect from Plex? Your saved Plex sign-in will be removed from this computer.'))return;
  stopPolling();disconnectBtn.disabled=true;
  try{
    await api('/api/plex/disconnect',{method:'POST'});
    pinbox.hidden=true;setConnected(false);resetServers();
    say('Disconnected. Your Plex sign-in was removed from this computer.');
  }catch(e){say(e.message,'error')}
  finally{disconnectBtn.disabled=false}
};

refreshBtn.onclick=async()=>{
  refreshBtn.disabled=true;say('Refreshing your servers…','busy');
  await loadServers();refreshBtn.disabled=false;
};

let isPhone=false;
async function loadPhone(){
  const st=$('#phone-status');
  try{renderPhone(await api('/api/phone'))}catch(e){st.textContent=e.message;st.dataset.tone='error'}
}
function renderPhone(s){
  const st=$('#phone-status'),toggle=$('#phone-toggle'),pairing=$('#phone-pairing');
  if(s.error){st.textContent=s.error;st.dataset.tone='error'}
  else if(s.running){st.textContent='Phone access is on.';st.dataset.tone='ok'}
  else{st.textContent='Phone access is off.';st.dataset.tone='idle'}
  toggle.textContent=s.running?'Turn off phone access':'Turn on phone access';
  pairing.hidden=!s.running;
  if(s.running){
    $('#phone-url').textContent=s.url;
    $('#phone-code').textContent=s.code?s.code.slice(0,3)+' '+s.code.slice(3):'— — —';
    $('#phone-code-note').textContent=s.code
      ?'Valid for '+Math.max(1,Math.round(s.code_expires_in/60))+' more minutes. One code pairs one phone.'
      :'No active code. Make a new one to pair another phone.';
  }
  const ts=s.tailscale||{},tsRow=$('#ts-row'),tsStatus=$('#ts-status');
  tsRow.hidden=!s.running;$('#ts-toggle').checked=!!ts.enabled;
  tsStatus.hidden=!s.running||(!ts.enabled&&!ts.error);
  tsStatus.className=ts.error?'note error':'note';
  tsStatus.textContent=ts.error||(ts.running?'Tailscale is on. Your phone needs Tailscale too, signed in to the same account, and pairs once for this address.':'');
  $('#ts-url-box').hidden=!ts.running;if(ts.running)$('#ts-url').textContent=ts.url;
  const list=$('#phone-devices');list.replaceChildren();
  s.devices.forEach(d=>{
    const li=el('li'),remove=el('button','ghost small','Remove');remove.type='button';
    li.append(el('span',null,d.name+' · paired '+new Date(d.paired_at).toLocaleDateString()),remove);
    remove.onclick=async()=>{
      if(!confirm('Remove '+d.name+'? It will need a new code to pair again.'))return;
      try{renderPhone(await api('/api/phone/devices/'+encodeURIComponent(d.id),{method:'DELETE'}))}catch(e){alert(e.message)}
    };
    list.append(li);
  });
}
$('#phone-toggle').onclick=async()=>{
  const btn=$('#phone-toggle'),on=btn.textContent.startsWith('Turn off');btn.disabled=true;
  try{renderPhone(await api('/api/phone/'+(on?'disable':'enable'),{method:'POST'}))}
  catch(e){const st=$('#phone-status');st.textContent=e.message;st.dataset.tone='error'}
  finally{btn.disabled=false}
};
$('#ts-toggle').onchange=async e=>{
  const box=e.target;box.disabled=true;
  try{renderPhone(await api('/api/phone/tailscale',{method:'POST',body:JSON.stringify({enabled:box.checked})}))}
  catch(err){box.checked=!box.checked;const st=$('#ts-status');st.hidden=false;st.className='note error';st.textContent=err.message}
  finally{box.disabled=false}
};
$('#phone-newcode').onclick=async()=>{try{renderPhone(await api('/api/phone/code',{method:'POST'}))}catch(e){alert(e.message)}};

(async()=>{
  try{isPhone=(await api('/api/session')).phone}catch{}
  if(isPhone){document.body.classList.add('phone-mode');$('#phone-panel').remove()}
  await loadServers();
  if(isPhone&&connectBtn.textContent==='Connect to Plex')say('Sign in to Plex on your PC first.');
  if(!isPhone){loadPhone();setInterval(()=>{if(!document.hidden)loadPhone()},15000)}
})();
</script>
</body>
</html>
"""


_PAIR_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pair this phone · Plexamp True Random</title>
<link rel="stylesheet" href="/static/app.css">
<style>
.pair{max-width:420px;margin:10vh auto;padding:0 18px}
.pair form{display:grid;gap:14px;margin-top:16px}
.pair input{width:100%;font:600 30px 'DM Mono',monospace;letter-spacing:.3em;text-align:center;padding:12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.pair .err{color:var(--red);margin:0;min-height:1.4em}
</style>
</head>
<body>
<main class="pair"><div class="panel">
<div class="panel-kicker">Plexamp True Random</div>
<h2>Pair this phone</h2>
<p class="panel-desc">Enter the 6-digit code shown on your PC under <strong>Phone access</strong>.</p>
<form id="pair-form">
<input id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="7" required aria-label="Pairing code">
<button type="submit">Pair phone</button>
<p id="msg" class="err" role="alert"></p>
</form>
</div></main>
<script>
document.getElementById('pair-form').onsubmit=async e=>{
  e.preventDefault();
  const msg=document.getElementById('msg');msg.textContent='';
  const code=document.getElementById('code').value.split(' ').join('');
  try{
    const r=await fetch('/api/phone/pair',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code})});
    if(r.ok){location.href='/';return}
    let d={};try{d=await r.json()}catch{}
    msg.textContent=typeof d.detail==='string'?d.detail:'Pairing failed. Check the code and try again.';
  }catch{msg.textContent='Couldn’t reach your PC. Is it on and running the app?'}
};
</script>
</body>
</html>
"""
