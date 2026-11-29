"""Local FastAPI application and browser UI."""
from __future__ import annotations

import base64
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from .plex.auth import PlexDeviceKey, PlexPin, PlexPinClient
from .plex.client import PlexClient, PlexError
from .plex.discovery import PlexServerResource, discover_servers, rank_connections
from .secure_store import WindowsCredentialStore

app = FastAPI(
    title="Plexamp True Random",
    description="Create unbiased, ordered randomized playlists for Plexamp.",
    version="0.1.0",
)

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
        except Exception as exc:
            last_error = exc
    reason = type(last_error).__name__ if last_error else "identity mismatch"
    raise HTTPException(status_code=502, detail=f"No advertised server connection succeeded ({reason})")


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
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Plexamp True Random</title>
<style>
:root{color-scheme:dark;font:16px system-ui;background:#111318;color:#f4f4f5}
body{max-width:760px;margin:8vh auto;padding:0 22px}h1{letter-spacing:-.04em;font-size:2.2rem;margin-bottom:.25rem}
p,.muted{color:#a1a1aa}.panel{background:#1c1f27;border:1px solid #343844;border-radius:14px;padding:22px;margin:22px 0}
button,a.button{display:inline-block;background:#e5a00d;color:#171717;font-weight:700;border:0;border-radius:9px;padding:12px 18px;text-decoration:none;cursor:pointer}
button.secondary{background:#343844;color:#fff}code{background:#111318;padding:3px 6px;border-radius:5px;overflow-wrap:anywhere}
#status{margin-top:14px;min-height:24px}.server{padding:14px 0;border-top:1px solid #343844}small{color:#a1a1aa}
</style></head><body>
<h1>Plexamp True Random</h1><p>Connect your Plex account and discover your remote music server.</p>
<section class="panel"><h2>1. Connect to Plex</h2><p id="status">Not connected.</p>
<button id="connect">Connect to Plex</button><div id="pinbox" hidden>
<p>Approve this code on the Plex authorization page:</p><h2><code id="pin"></code></h2>
<a id="authorize" class="button" target="_blank" rel="noopener noreferrer">Authorize with Plex</a>
<p>Keep this page open while Plex approval is detected.</p></div></section>
<section class="panel"><h2>2. Your Plex servers</h2><div id="servers" class="muted">Connect to load your servers.</div></section>
<script>
const statusEl=document.querySelector('#status'),pinbox=document.querySelector('#pinbox');let pollTimer=null;
async function api(path,opts={}){const r=await fetch(path,{...opts,headers:{'Content-Type':'application/json',...(opts.headers||{})}});const d=await r.json();if(!r.ok)throw new Error(d.detail||'Request failed');return d}
function say(s){statusEl.textContent=s}
function renderServers(servers){
 const root=document.querySelector('#servers');root.replaceChildren();
 if(!servers.length){root.textContent='No Plex Media Servers were returned for this account.';return}
 servers.forEach(server=>{
  const div=document.createElement('div');div.className='server';const name=document.createElement('strong');name.textContent=server.name;
  const detail=document.createElement('p');detail.textContent=server.connections.length+' advertised connection(s)';
  const btn=document.createElement('button');btn.className='secondary';btn.textContent='Test connection & list music libraries';
  const result=document.createElement('div');result.className='muted';
  btn.onclick=async()=>{btn.disabled=true;result.textContent='Testing advertised connections…';try{const data=await api('/api/plex/libraries/'+encodeURIComponent(server.machine_identifier));result.textContent='Connected via '+data.connection+' — '+data.libraries.length+' music library/libraries';data.libraries.forEach(lib=>{const p=document.createElement('p');p.textContent=lib.title+' ('+lib.library_type+')';result.append(p)})}catch(e){result.textContent=e.message}finally{btn.disabled=false}};
  div.append(name,detail,btn,result);root.append(div);
 });
}
document.querySelector('#connect').onclick=async()=>{
 try{say('Creating secure Plex authorization request…');const d=await api('/api/plex/connect',{method:'POST'});
 document.querySelector('#pin').textContent=d.code;document.querySelector('#authorize').href=d.auth_url;pinbox.hidden=false;say('Waiting for approval in Plex…');
 if(pollTimer)clearInterval(pollTimer);
 pollTimer=setInterval(async()=>{try{const p=await api('/api/plex/pin/'+d.pin_id);if(p.status==='connected'){clearInterval(pollTimer);say('Plex account connected.');renderServers(p.servers||[]);pinbox.hidden=true}}catch(e){clearInterval(pollTimer);say(e.message)}},2500);
 }catch(e){say(e.message)}
};
api('/api/plex/servers').then(d=>{if(d.connected){say('Plex account token is stored. Reconnect to refresh the server list.')}}).catch(()=>{});
</script></body></html>"""
