"""Smoke tests for the local landing page. No Plex server is needed."""
import time

import pytest
from fake_plex import FakePlexServer
from fastapi.testclient import TestClient

from plexamp_true_random import main
from plexamp_true_random.main import app
from plexamp_true_random.plex.client import PlexClient
from plexamp_true_random.plex.discovery import PlexConnection, PlexServerResource


def test_landing_page_serves_html_with_required_controls():
    response = TestClient(app).get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    for element_id in ("connect", "disconnect", "refresh", "pinbox", "pin", "authorize", "servers", "status"):
        assert f'id="{element_id}"' in html
    for endpoint in ("/api/plex/connect", "/api/plex/pin/", "/api/plex/servers",
                     "/api/plex/libraries/", "/api/plex/disconnect"):
        assert endpoint in html


def test_landing_page_does_not_use_inner_html():
    # Server names and library titles come from Plex; they must be inserted as text.
    assert "innerHTML" not in TestClient(app).get("/").text


# --- Playlist job endpoints ------------------------------------------------------


class MemoryStore:
    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets

    def get_secret(self, account: str) -> str | None:
        return self.secrets.get(account)


@pytest.fixture
def plex_setup(monkeypatch):
    fake = FakePlexServer(tracks=[(str(1000 + i), f"T{i}") for i in range(450)])
    server = PlexServerResource(
        name="NAS", machine_identifier=fake.machine_identifier, access_token="server-token",
        connections=(PlexConnection("http://192.168.1.5:32400", True, False, "http"),),
    )
    monkeypatch.setattr(main, "_servers", {server.machine_identifier: server})
    monkeypatch.setattr(main, "_jobs", {})
    monkeypatch.setattr(
        main, "_store", MemoryStore({f"server-token:{server.machine_identifier}": "server-token"})
    )
    monkeypatch.setattr(
        main, "PlexClient",
        lambda uri, token: PlexClient(uri, token, transport=fake.transport()),
    )
    return fake


def wait_for_job(client: TestClient, job_id: str) -> dict:
    for _ in range(200):
        job = client.get(f"/api/plex/playlists/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_playlist_job_creates_verified_playlist(plex_setup):
    with TestClient(app) as client:
        started = client.post(
            "/api/plex/playlists",
            json={"machine_identifier": "abc123", "library_key": "7", "title": " My Mix "},
        )
        assert started.status_code == 202
        job = wait_for_job(client, started.json()["job_id"])
    assert job["status"] == "done", job
    assert job["title"] == "My Mix"
    assert job["track_count"] == 450
    stored = plex_setup.playlists[job["playlist_key"]]
    assert sorted(stored) == sorted(k for k, _ in plex_setup.tracks)
    assert "task" not in job


def test_playlist_job_reports_verification_failure(plex_setup):
    plex_setup.reorder_on_read = True
    with TestClient(app) as client:
        started = client.post(
            "/api/plex/playlists", json={"machine_identifier": "abc123", "library_key": "7"}
        )
        job = wait_for_job(client, started.json()["job_id"])
    assert job["status"] == "failed"
    assert "did not store the shuffled order" in job["error"]
    assert job["playlist_key"] == "9000"
    assert job["title"].startswith("True Random ")


def test_playlist_request_validation(plex_setup):
    with TestClient(app) as client:
        unknown = client.post(
            "/api/plex/playlists", json={"machine_identifier": "nope", "library_key": "7"}
        )
        bad_key = client.post(
            "/api/plex/playlists", json={"machine_identifier": "abc123", "library_key": "7/../x"}
        )
        missing = client.get("/api/plex/playlists/jobs/does-not-exist")
    assert unknown.status_code == 404
    assert bad_key.status_code == 422
    assert missing.status_code == 404


def test_only_one_playlist_job_runs_at_a_time(plex_setup):
    main._jobs["busy"] = main._PlaylistJob(job_id="busy", title="x")
    with TestClient(app) as client:
        response = client.post(
            "/api/plex/playlists", json={"machine_identifier": "abc123", "library_key": "7"}
        )
    assert response.status_code == 409


def test_active_job_endpoint_reports_only_running_jobs(plex_setup):
    with TestClient(app) as client:
        assert client.get("/api/plex/playlists/active").json() == {"job": None}
        main._jobs["old"] = main._PlaylistJob(job_id="old", title="Done", status="done")
        assert client.get("/api/plex/playlists/active").json() == {"job": None}
        main._jobs["now"] = main._PlaylistJob(job_id="now", title="Mix", stage="creating", done=400, total=1000)
        job = client.get("/api/plex/playlists/active").json()["job"]
    assert job["job_id"] == "now"
    assert (job["stage"], job["done"], job["total"]) == ("creating", 400, 1000)
