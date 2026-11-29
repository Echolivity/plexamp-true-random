# Plexamp True Random

A Windows-first companion application for creating genuinely randomized, ordered music playlists in Plex, ready to play in Plexamp.

## Status

Early development. The initial goal is a reliable local companion app—not a Plexamp modification or a replacement for Plex Media Server.

## Planned workflow

1. Connect securely to a Plex Media Server.
2. Discover music libraries and enumerate tracks with pagination.
3. Generate an unbiased permutation using Fisher–Yates and unbiased bounded random values.
4. Create a normal ordered Plex audio playlist.
5. Read the playlist back and verify its membership and order.
6. Play the playlist in Plexamp.

## Design principles

- No dependence on Plex's built-in shuffle endpoint for randomization.
- Preserve Plex rating keys and track metadata.
- Handle large libraries efficiently.
- Keep Plex credentials local and protected.
- Make the randomization process testable and reproducible where appropriate.

## Planned v1 stack

- Python
- FastAPI
- Lightweight browser UI
- Plex Media Server API

The randomization engine will be independently tested and may reuse concepts from [Echolivity/foo-true-random](https://github.com/Echolivity/foo-true-random).

## License

To be decided before the first public release.
