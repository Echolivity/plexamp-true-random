"""Local HTTP application entry point."""
from fastapi import FastAPI

app = FastAPI(
    title="Plexamp True Random",
    description="Create unbiased, ordered randomized playlists for Plexamp.",
    version="0.1.0",
)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "plexamp-true-random"}
