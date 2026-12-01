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
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next connection"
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
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Plexamp True Random</title>
<style>
:root{
  --bg:#0f1115;--surface:#171a21;--surface-2:#1f232c;--border:#2b303b;
  --text:#f4f4f5;--muted:#a1a1aa;--accent:#e5a00d;--accent-ink:#1a1405;
  --ok:#4ade80;--err:#f87171;
  color-scheme:dark;
  font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  background:var(--bg);color:var(--text);
}
@media (prefers-color-scheme:light){
  :root{color-scheme:light;--bg:#f5f5f3;--surface:#fff;--surface-2:#f0f0ed;--border:#e0e0db;
    --text:#18181b;--muted:#5b5b63;--ok:#16a34a;--err:#b91c1c}
}
*{box-sizing:border-box}
body{margin:0}
main{max-width:720px;margin:0 auto;padding:clamp(28px,8vh,72px) 20px 48px}
.hero{display:flex;gap:16px;align-items:center}
.mark{flex:none;width:48px;height:48px;border-radius:12px;display:grid;place-items:center;background:var(--accent);color:var(--accent-ink)}
h1{margin:0;font-size:clamp(1.6rem,4vw,2.1rem);letter-spacing:-.03em;line-height:1.15}
.lede{margin:.25rem 0 0;color:var(--muted)}
.notice{margin:24px 0 0;padding:10px 14px;border:1px dashed var(--border);border-radius:10px;color:var(--muted);font-size:.9rem}
.card{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:22px;margin-top:18px}
.card-head{display:flex;align-items:center;gap:12px;margin-bottom:12px}
.card-head h2{margin:0;font-size:1.1rem;flex:1}
.step{flex:none;width:28px;height:28px;border-radius:50%;display:grid;place-items:center;font-size:.85rem;font-weight:700;background:var(--surface-2);border:1px solid var(--border);color:var(--muted)}
.done .step{background:var(--ok);border-color:transparent;color:#052e16}
.status{display:flex;align-items:center;gap:8px;margin:0 0 16px;color:var(--muted)}
.status::before{content:"";flex:none;width:8px;height:8px;border-radius:50%;background:var(--muted)}
.status[data-tone=busy]::before{background:var(--accent);animation:pulse 1.2s ease-in-out infinite}
.status[data-tone=ok]{color:var(--text)}
.status[data-tone=ok]::before{background:var(--ok)}
.status[data-tone=error]{color:var(--err)}
.status[data-tone=error]::before{background:var(--err)}
.actions{display:flex;flex-wrap:wrap;gap:10px}
button,a.button{font:inherit;font-weight:650;display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:42px;padding:0 18px;border-radius:10px;border:1px solid transparent;background:var(--accent);color:var(--accent-ink);text-decoration:none;cursor:pointer;transition:filter .15s}
button:hover,a.button:hover{filter:brightness(1.08)}
button:disabled{opacity:.55;cursor:progress}
button.secondary{background:var(--surface-2);color:var(--text);border-color:var(--border)}
button.ghost{background:transparent;color:var(--muted);min-height:34px;padding:0 12px;border-color:var(--border)}
[hidden]{display:none!important}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.pinbox{margin-top:18px;padding:18px;border-radius:12px;background:var(--surface-2);border:1px solid var(--border);text-align:center}
.pinbox p{margin:0 0 10px;color:var(--muted)}
.pin{display:block;margin:4px 0 16px;font:700 2rem/1.2 ui-monospace,SFMono-Regular,Consolas,monospace;letter-spacing:.2em;color:var(--text);user-select:all;overflow-wrap:anywhere}
.pinbox .hint{margin:14px 0 0;font-size:.9rem;display:flex;align-items:center;justify-content:center;gap:8px}
.spinner{flex:none;width:14px;height:14px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}
.empty{color:var(--muted)}
.server{padding:16px 0;border-top:1px solid var(--border)}
.server:first-child{border-top:0;padding-top:4px}
.server-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.server small{display:block;color:var(--muted)}
.result{margin-top:12px;color:var(--muted);font-size:.95rem}
.result:empty{display:none}
.result.error{color:var(--err)}
.result .via{margin:0 0 8px;overflow-wrap:anywhere}
.libs{list-style:none;padding:0;margin:0;display:flex;flex-wrap:wrap;gap:8px}
.libs li{padding:6px 12px;border-radius:999px;background:var(--surface-2);border:1px solid var(--border);color:var(--text)}
footer{margin-top:28px;color:var(--muted);font-size:.85rem;text-align:center}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes pulse{50%{opacity:.35}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<main>
<header class="hero">
  <div class="mark" aria-hidden="true">
    <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3h5v5"/><path d="M4 20 21 3"/><path d="M21 16v5h-5"/><path d="M15 15l6 6"/><path d="M4 4l5 5"/></svg>
  </div>
  <div>
    <h1>Plexamp True Random</h1>
    <p class="lede">Connect your Plex account and find the music libraries on your server.</p>
  </div>
</header>
<p class="notice">Early preview: shuffled playlist creation isn’t available yet.</p>

<section class="card" id="step-connect" aria-labelledby="h-connect">
  <div class="card-head"><span class="step">1</span><h2 id="h-connect">Connect to Plex</h2></div>
  <p id="status" class="status" data-tone="idle" role="status" aria-live="polite">Checking for a saved Plex sign-in…</p>
  <div class="actions">
    <button id="connect">Connect to Plex</button>
    <button id="disconnect" class="secondary" hidden>Disconnect</button>
  </div>
  <div id="pinbox" class="pinbox" hidden>
    <p>Approve this code on the Plex sign-in page:</p>
    <code id="pin" class="pin"></code>
    <a id="authorize" class="button" target="_blank" rel="noopener noreferrer">Open Plex to approve</a>
    <p class="hint"><span class="spinner" aria-hidden="true"></span>Keep this page open. It updates once you approve.</p>
  </div>
</section>

<section class="card" aria-labelledby="h-servers">
  <div class="card-head"><span class="step">2</span><h2 id="h-servers">Your Plex servers</h2><button id="refresh" class="ghost" hidden>Refresh</button></div>
  <div id="servers" class="empty">Connect to Plex to see your servers.</div>
</section>

<footer>Runs only on this computer. Plex sign-ins are kept in Windows Credential Manager and never shown on this page.</footer>
</main>
<script>
const $=s=>document.querySelector(s);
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
    const btn=el('button','secondary','Find music libraries');
    const result=el('div','result');result.setAttribute('aria-live','polite');
    btn.onclick=async()=>{
      btn.disabled=true;result.className='result';result.textContent='Trying connections…';
      try{
        const data=await api('/api/plex/libraries/'+encodeURIComponent(server.machine_identifier));
        result.replaceChildren(el('p','via','Connected via '+data.connection));
        if(!data.libraries.length){result.append(el('p',null,'No music libraries on this server.'))}
        else{const ul=el('ul','libs');data.libraries.forEach(l=>ul.append(el('li',null,l.title)));result.append(ul)}
      }catch(e){result.className='result error';result.textContent=e.message}
      finally{btn.disabled=false}
    };
    head.append(info,btn);row.append(head,result);serversEl.append(row);
  });
}

async function loadServers(){
  try{
    const d=await api('/api/plex/servers');
    if(d.connected){setConnected(true);say('Plex account connected.','ok');renderServers(d.servers||[])}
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

loadServers();
</script>
</body>
</html>
"""
