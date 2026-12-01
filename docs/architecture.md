# Initial architecture

## Scope

This is a local companion to Plex Media Server. Plexamp remains the playback client. The companion creates a standard ordered audio playlist in Plex; it does not modify Plexamp or claim control over its active session.

## v1 flow

1. Authenticate to the user's Plex Media Server.
2. Discover music libraries.
3. Enumerate tracks using paginated library requests.
4. Retain each track's Plex rating key and metadata needed for selection and verification.
5. Shuffle the selected keys with Fisher-Yates and an unbiased bounded random source.
6. Create a standard Plex playlist in the resulting order.
7. Fetch the created playlist and verify exact membership and order.

## Randomness

The initial Python implementation uses Python's secrets.randbelow, which provides cryptographically strong randomness and avoids modulo-reduction bias. Fisher-Yates performs one bounded draw for each position except the first.

The randomizer accepts an injected bounded-random function so deterministic tests can verify edge cases. Any future native engine must preserve the same contract and document its entropy source and failure behavior.

## Scale

The target library is large. Enumeration must be paginated, avoid loading unnecessary artwork or full metadata, and expose progress. Do not assume one request can return the entire library.

## Security

- Keep Plex tokens on the local machine.
- Never commit tokens, credentials, or populated environment files.
- Bind the local service to loopback by default.
- Do not log authorization headers or tokens.
- Validate server-provided identifiers before using them in requests.

## Open decisions

- Plex authentication and discovery flow.
- Playlist creation endpoint behavior and ordering semantics.
- Whether the native C++ randomizer is worth integrating after the Python implementation is validated.
- Packaging and Windows installer strategy.
- Android support. Playback already works: playlists live on the Plex server, so Plexamp on Android plays them. Open question is whether playlists can be *created* from a phone. Preferred option: keep the companion on the Windows PC and add an Android-friendly way to trigger it. This conflicts with the loopback-only binding above, so it needs its own authentication design. Running the companion on Android itself would need a replacement for Windows Credential Manager token storage. Blocked on resolving Plex connectivity.
