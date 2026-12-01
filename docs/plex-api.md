# Plex connection and library enumeration

## Connection inputs

The first connection workflow accepts a Plex Media Server base URL and a Plex token supplied by the user. The token is sent in the `X-Plex-Token` request header and is never placed in a URL or included in application error messages.

Use the server's local address when the app runs on the same network. HTTPS is preferred when the server supports it. The client disables redirects so an authorization header is not forwarded to another host, and disables environment proxy discovery for this local-server connection.

## Endpoints used

- `GET /`: verify server reachability and read the server machine identifier.
- `GET /library/sections`: discover music libraries.
- `GET /library/sections/{sectionKey}/all?type=10`: enumerate track metadata.
- `POST /playlists?type=audio&smart=0&title=…&uri=…`: create an ordinary audio playlist from the first batch of tracks.
- `PUT /playlists/{playlistKey}/items?uri=…`: append each further batch, in order.
- `GET /playlists/{playlistKey}/items`: read the playlist back, paginated, to verify the stored order.

Playlist items are referenced as `server://{machineIdentifier}/com.plexapp.plugins.library/library/metadata/{key1},{key2},…`. Keys travel in the URL, so they are sent in batches of 200 (about 1.5 KB of keys per request). Rating keys and the machine identifier are validated before they are placed in a URI.

## Shuffled playlist creation

`playlist.create_shuffled_playlist` loads every track in the library, shuffles the list with Fisher–Yates (`randomizer.py`), creates the playlist in batches, then reads it back and compares it position by position with the intended order. If Plex stored anything different, the job fails and reports the playlist's key; the app never deletes playlists automatically.

The local API runs this as a background job (`POST /api/plex/playlists`, then poll `GET /api/plex/playlists/jobs/{jobId}`), one job at a time.

The track endpoint is requested with Plex container pagination parameters. The client yields one page at a time and preserves each track's `ratingKey`, which is the identifier needed for later playlist operations.

## Current limitations

- Token acquisition is currently manual; a guided Plex OAuth/PIN flow is a later task.
- The current client reads music libraries only.
- Playlist creation is tested against a simulated server only. Batch size, request timing and Plex's behaviour with very large playlists still need confirming on a real server.
- Some Plex clients display only part of a very long playlist, and Plexamp limits downloads of long playlists. Neither affects the stored order.
- Network access and API behavior should be tested against a real Plex server before relying on it for a full-library scan.
