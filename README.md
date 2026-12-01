# Plexamp True Random

**Website:** https://echolivity.github.io/plexamp-true-random/

A Windows-first companion application for creating genuinely randomized, ordered music playlists in Plex, ready to play in Plexamp.

## Current status

Early development. The current milestone includes:
- Plex browser PIN sign-in using an Ed25519 device key and signed device JWT.
- Remote Plex Media Server discovery through the signed-in Plex account.
- Server-specific access tokens stored locally.
- Windows Credential Manager integration for persistent secrets.
- A local browser UI to authorize Plex and test remote server connections.
- Music-library section discovery after a server connection is verified.
- Unbiased Fisher–Yates shuffling of every track in a library, using cryptographically secure randomness.
- Creation of an ordinary Plex playlist in that shuffled order, with a read-back check that Plex stored the exact order. Tested against a simulated server only so far.
- Filters built on the page from the fields your Plex server supports (track, album and artist fields; AND/OR groups), a random sample of N tracks, optional artist or album spacing, and replacing the tracks of a playlist this app made earlier.

This is a companion application, not a Plexamp modification or a replacement for Plex Media Server.

## Start the app (Windows)

Double-click **`Start Plexamp True Random.bat`** in the project folder. It updates to the latest version (if Git is installed), sets up Python on first run, starts the app and opens it in your browser. Keep its window open while you use the app; close it to stop. If the app is already running, it just opens the browser and never stops a running copy, which may be creating a playlist.

To start it from your desktop, right-click the file and choose **Send to → Desktop (create shortcut)**.

## Use it from your phone

1. On the PC, under **Phone access**, choose **Turn on phone access**. The first time, Windows may ask whether Python can use the network: allow **Private networks** only.
2. On your phone, connected to the same Wi-Fi, open the address shown (for example `http://192.168.100.98:8766/`) and enter the 6-digit pairing code.
3. Create playlists as on the PC. They appear in Plexamp as usual.

Phone access is off until you turn it on, and the PC must be on and running the app. Each phone pairs once; you can remove paired phones on the PC. A phone can browse libraries and create or replace playlists, but it can't sign in to or out of Plex, manage phone access, or see any Plex token. Codes expire after 10 minutes and are cancelled after 5 wrong attempts. Traffic between phone and PC is plain HTTP on your home network.

### Away from home, with Tailscale

[Tailscale](https://tailscale.com) connects your own devices over an encrypted private network, with nothing opened on your router.

1. Install Tailscale on the PC and on the phone, and sign in to both with the same account.
2. On the PC, with phone access on, tick **Also allow over Tailscale, from anywhere**. A second address appears, starting with `http://100.`.
3. On the phone, with Tailscale connected, open that address and pair once more. Browsers keep pairings per address, so this counts as a second paired device.

Untick the box to close the Tailscale address; home access stays on. Tailscale marks its Windows network as Private, so the same firewall permission applies. Don't use router port forwarding instead: that would put the app on the open internet.

## Windows quick start

Requires Python 3.11 or newer.

Open PowerShell in the project directory:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m uvicorn plexamp_true_random.main:app --host 127.0.0.1 --port 8765
```

Open http://127.0.0.1:8765 in your browser and select **Connect to Plex**.

The app binds to loopback only. Do not change the host to 0.0.0.0 or expose this development UI to your LAN or the public internet.

Run tests:

```powershell
python -m pytest
```

## Authentication and security

- Sign-in is performed on Plex's official authorization page.
- The application does not ask for or handle your Plex password.
- The app uses a generated Ed25519 device key for the PIN/JWT flow.
- On Windows, the account token, server tokens, and device private key are stored through Windows Credential Manager (DPAPI-backed).
- Tokens are never returned by the browser UI or written to the repository.
- Pending PIN state is held in memory and expires when the app exits.
- The UI is intended for local use on a trusted Windows desktop only.

If Windows Credential Manager is unavailable, secret persistence fails closed; there is no plaintext fallback.

## Planned workflow

1. Connect securely to a Plex account and discover remote servers.
2. Enumerate music libraries with bounded pagination.
3. Generate an unbiased permutation using Fisher–Yates and unbiased bounded random values.
4. Create a normal ordered Plex audio playlist.
5. Read the playlist back and verify exact membership and order.
6. Play the playlist in Plexamp.

## Design principles

- No dependence on Plex's built-in shuffle endpoint for randomization.
- Preserve Plex rating keys and track metadata.
- Handle very large libraries efficiently.
- Keep credentials local and protected by the operating system.
- Test randomization independently and make it reproducible where appropriate.

## Planned v1 stack

- Python
- FastAPI
- Lightweight local browser UI
- Plex Media Server API

The randomization engine is independently tested and may reuse concepts from [Echolivity/foo-true-random](https://github.com/Echolivity/foo-true-random).

## License

[MIT](LICENSE). Not affiliated with Plex, Inc. Plex and Plexamp are trademarks of their owner.
