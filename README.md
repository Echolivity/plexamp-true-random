# Plexamp True Random

**Website:** https://echolivity.github.io/plexamp-true-random/

A Windows-first companion application for creating genuinely randomized, ordered music playlists in Plex, ready to play in Plexamp.

> **Early preview (v0.1.0).** Tested on one Windows 10 PC with one Plex Media Server. Expect rough edges.

## Status

Checked on 3 December 2026. "Real server" means a Windows 10 PC with one Plex Media Server and a 244,514-track music library. "Simulation" means the automated test suite (199 tests) running against a simulated Plex server.

**Verified on a real Plex server**
- Plex sign-in, server discovery and library listing.
- Shuffling a whole library into one playlist: 244,514 tracks, with every position read back from Plex and checked. It took about 2 hours 20 minutes, almost all of it Plex adding tracks.
- Genre and mood filters.
- A random sample of N tracks.
- Replacing the tracks of a playlist this app made, keeping the same playlist.
- Pairing a phone over home Wi-Fi.

**Tested in simulation only**
- Other filter fields (year, rating, duration and the rest) and AND/OR groups.
- Creating playlists from a paired phone.
- Reconnecting to a running job after a page reload.
- Stopping a running job.
- Complete-read check (count and duplicate check, with retries).
- Finishing unfinished playlists.
- Verification receipts, re-checking and the standalone checker.
- Rolling cycles.
- Presets.
- Skipping duplicate songs and one song per artist.

**Not yet tested**
- The double-click Windows launcher.
- Phone access over Tailscale.
- Windows 11, other PCs and other Plex servers. Other operating systems aren't supported: secrets are stored only in Windows Credential Manager.

**Known limitations**
- Very large playlists are slow to build: Plex takes longer to add each batch as the playlist grows.
- Phone access uses plain HTTP on your home network.

This is a companion application, not a Plexamp modification or a replacement for Plex Media Server.

## How it works

1. Sign in with Plex's own PIN page and find your servers and music libraries.
2. Read every track in the library, or only those matching your filters, page by page. The read is accepted only if Plex's track count before and after matches the number of tracks read and no track appears twice; otherwise it is retried, up to three times, and then stopped with an error. This catches a library that changes mid-read (for example while Plex is scanning), which could otherwise skip or repeat tracks.
3. Shuffle with Fisher–Yates, using `secrets.randbelow` for unbiased random numbers. Optionally skip repeats (duplicate songs, or all but one song per artist) and keep a random sample. Every option keeps the order fully random.
4. Save the intended order on this PC, then write an ordinary Plex audio playlist in that order, 200 tracks per request, or replace the tracks of one this app made.
5. Read the playlist back and check that every position matches. Only then is the saved order removed. If anything doesn't match, it's reported and the playlist is listed under **Unfinished playlists**.
6. Play it in Plexamp.

A running job can be stopped at any time. The message says exactly what was changed in Plex.

## Verification receipts

*Tested in simulation only.*

Every playlist that is written and verified gets a receipt, kept in `%APPDATA%\PlexampTrueRandom\receipts` (the newest 30; no tokens). It records:

- **What was eligible:** the library, filters, which repeats were skipped and the sample size, with counts of eligible tracks, candidates (after skipping repeats) and tracks in the playlist.
- **Checks, computed from the data, not assumed:** no track listed twice by Plex; every eligible track is a candidate (unless repeats were skipped); no track twice in the playlist; for a full shuffle, every candidate exactly once; for a sample, the right number, all drawn from the candidates; every position read back from Plex matches. If any check before writing fails, nothing is written.
- **Randomness:** Fisher–Yates using `secrets.randbelow`.
- **Fingerprints:** SHA-256 of the rating keys as UTF-8, joined with a newline (no trailing newline). The eligible and candidate fingerprints use the keys in ascending numeric order; the order and read-back fingerprints use playlist order.
- **The full order,** with titles and artists.

Under **Receipts** on the app page:

- **Check again** reads the playlist from Plex now and compares every position with the receipt, so you can see whether it has changed since. It changes nothing.
- **Receipt** downloads the JSON file.
- **Order (CSV)** downloads position, rating key, title and artist.

To check a receipt without the app, run `python tools/verify_receipt.py receipt-xxxxxxxx.json`. It uses only Python's standard library, recomputes the fingerprints from the track list, and checks for duplicates and matching counts.

Rolling cycle batches are verified the same way but don't get receipts yet.

## Unfinished playlists

*Tested in simulation only.*

If writing is interrupted (you press Stop, the connection drops, the app closes, or Plex returns an error), the playlist is left partly written. When replacing, its old tracks are already gone. The intended order is saved in `%APPDATA%\PlexampTrueRandom\unfinished` before writing starts, so the playlist appears under **Unfinished playlists**:

- **Finish** reads the playlist back from Plex. If it holds the start of the intended order, only the rest is added; otherwise its tracks are replaced. Then every position is checked, as usual. A preset's playlist is recorded against the preset once finished.
- **Forget** stops listing it and changes nothing in Plex.

If the playlist was deleted in Plex meanwhile, Finish makes a new one. If it's no longer marked as made by this app, Finish refuses. Rolling cycles don't use this list: a cycle only moves on after a verified write, so pressing **Next** again rewrites the same batch.

## Skipping repeats

*Tested in simulation only.*

Under **Repeats**:

- **Skip duplicate songs** keeps one copy of each song with the same title and artist. Matching ignores case, accents, punctuation and "&" versus "and", so *Roots Rock Reggae* and *Roots, Rock, Reggae* count as one song. Tracks with no title are never merged.
- **Also skip other versions** goes further: it ignores bracketed notes and dash suffixes in titles (live, remastered, remix) and featured artists.
- **One song per artist** keeps a single track by each artist. Featured artists are ignored ("Artist feat. Guest" counts as Artist). On compilations the track artist is used. Tracks with no known artist, or credited only to "Various Artists", are all kept.

How it stays fair: the tracks are shuffled, the first copy of each song (or artist) is kept, and the kept tracks are shuffled again with fresh randomness. The first shuffle makes every copy equally likely to be kept. The second is needed because otherwise an artist with many tracks would tend to land near the top. Tests check every possible outcome on small examples to confirm that each song and each order is equally likely. Presets and rolling cycles remember this setting.

Earlier versions offered artist and album *spacing*. It was removed because it made the order less than fully random. Presets saved with spacing still load and simply run without it.

## Presets

*Tested in simulation only.*

When creating a playlist, tick **Save these settings as a preset you can refresh in one tap**. The preset remembers the library, filters, how many tracks and which repeats to skip, and the playlist it made, with a plain-English summary such as "Mood is Bittersweet · 25 tracks · one song per artist".

Under **Presets**, **Refresh** shuffles again with the same settings and replaces the tracks in the same playlist; it works from the PC or a paired phone. If the playlist was deleted in Plex, a new one is made; if it's no longer marked as made by this app, the refresh is refused. Presets are stored in `%APPDATA%\PlexampTrueRandom\presets` (no secrets). **Remove** forgets a preset on this PC; its playlist stays in Plex. Rolling cycles are saved automatically, so they don't need a preset.

## Rolling cycles

*Tested in simulation only.*

A whole-library playlist can take hours for Plex to build. A rolling cycle avoids that while keeping the no-repeat promise for the whole library:

1. Under **How many**, choose **A rolling cycle of 1,000 tracks at a time** (or any batch size up to 50,000).
2. The app shuffles every matching track once, saves that order on this PC, and fills a new playlist with the first batch.
3. Each time you press **Next** under **Rolling cycles** (from the PC or a paired phone), the same playlist is refilled with the next batch. A 1,000-track batch should take seconds rather than hours, but that hasn't been measured on a real server yet.
4. When every track has been used, the next refresh shuffles a new cycle from the library as it is then.

Every track is used exactly once per cycle. Tracks deleted since the cycle began are skipped and the batch is topped up; tracks added join the next cycle. The last batch of a cycle may be shorter. A cycle moves on only after its batch is written and verified, so a failed refresh can be retried. Spacing and replacing aren't available for cycles.

The order is stored as Plex track IDs (no secrets) in `%APPDATA%\PlexampTrueRandom\cycles`. **Remove** forgets a cycle on this PC; its playlist stays in Plex.

## Start the app (Windows)

*The launcher is new and not yet tested on Windows. If it doesn't work, use the manual steps under Windows quick start.*

Double-click **`Start Plexamp True Random.bat`** in the project folder. It updates to the latest version (if Git is installed), sets up Python on first run, starts the app and opens it in your browser. Keep its window open while you use the app; close it to stop. If the app is already running, it just opens the browser and never stops a running copy, which may be creating a playlist.

To start it from your desktop, right-click the file and choose **Send to → Desktop (create shortcut)**.

## Use it from your phone

*Pairing over home Wi-Fi is verified; creating playlists from a phone is tested in simulation only.*

1. On the PC, under **Phone access**, choose **Turn on phone access**. The first time, Windows may ask whether Python can use the network: allow **Private networks** only.
2. On your phone, connected to the same Wi-Fi, open the address shown (for example `http://192.168.100.98:8766/`) and enter the 6-digit pairing code.
3. Create playlists as on the PC. They appear in Plexamp as usual.

Phone access is off until you turn it on, and the PC must be on and running the app. Each phone pairs once; you can remove paired phones on the PC. A phone can browse libraries and create or replace playlists, but it can't sign in to or out of Plex, manage phone access, or see any Plex token. Codes expire after 10 minutes and are cancelled after 5 wrong attempts. Traffic between phone and PC is plain HTTP on your home network.

### Away from home, with Tailscale

*Not yet tested with real Tailscale devices.*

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

The app listens on 127.0.0.1 only. Optional phone access (off by default) opens a separate, paired listener on your home network; see above. Don't change `--host` to `0.0.0.0` or expose the app to the public internet.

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
- The UI is intended for use on a trusted Windows PC. Phone access, if you turn it on, is limited to paired phones and to playlist features.

If Windows Credential Manager is unavailable, secret persistence fails closed; there is no plaintext fallback.

## Design principles

- No dependence on Plex's built-in shuffle endpoint for randomization.
- Preserve Plex rating keys and track metadata.
- Handle very large libraries with bounded memory and pagination.
- Keep credentials local and protected by the operating system.
- Test randomization independently and make it reproducible where appropriate.

## Built with

- Python 3.11+, FastAPI and uvicorn
- httpx for the Plex Media Server API
- keyring (Windows Credential Manager) and cryptography (Ed25519 device key)
- A local browser UI with no build step

The randomization engine is independently tested and may reuse concepts from [Echolivity/foo-true-random](https://github.com/Echolivity/foo-true-random).

## License

[MIT](LICENSE). Not affiliated with Plex, Inc. Plex and Plexamp are trademarks of their owner.
