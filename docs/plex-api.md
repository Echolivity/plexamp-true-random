# Plex connection and library enumeration

## Connection inputs

The first connection workflow accepts a Plex Media Server base URL and a Plex token supplied by the user. The token is sent in the `X-Plex-Token` request header and is never placed in a URL or included in application error messages.

Use the server's local address when the app runs on the same network. HTTPS is preferred when the server supports it. The client disables redirects so an authorization header is not forwarded to another host, and disables environment proxy discovery for this local-server connection.

## Endpoints used

- `GET /`: verify server reachability and read the server machine identifier.
- `GET /library/sections`: discover music libraries.
- `GET /library/sections/{sectionKey}/all?type=10`: enumerate track metadata.

The track endpoint is requested with Plex container pagination parameters. The client yields one page at a time and preserves each track's `ratingKey`, which is the identifier needed for later playlist operations.

## Current limitations

- Token acquisition is currently manual; a guided Plex OAuth/PIN flow is a later task.
- The current client reads music libraries only.
- Playlist creation and order verification are intentionally not implemented yet.
- Network access and API behavior should be tested against a real Plex server before relying on it for a full-library scan.
