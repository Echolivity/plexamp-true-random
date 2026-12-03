"""Smoke tests for the local landing page. No Plex server is needed."""
import time

import pytest
from fake_plex import FakePlexServer, FakeTrack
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
    assert 'href="/static/app.css"' in html
    styles = TestClient(app).get("/static/app.css")
    assert styles.status_code == 200
    assert "Your library." not in styles.text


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
    monkeypatch.setattr(main, "_schemas", {})
    monkeypatch.setattr(main, "_choices", {})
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


def test_filter_schema_choices_and_count_endpoints(plex_setup):
    plex_setup.rich_tracks = [
        FakeTrack(str(i), genres=("11",) if i < 30 else ("12",), year=1970 + i) for i in range(60)
    ]
    with TestClient(app) as client:
        schema = client.get("/api/plex/libraries/abc123/7/filters").json()
        choices = client.get("/api/plex/libraries/abc123/7/choices", params={"field": "album.genre"})
        no_choices = client.get("/api/plex/libraries/abc123/7/choices", params={"field": "album.year"})
        count = client.post("/api/plex/libraries/abc123/7/count", json={"filters": {"match": "all", "rules": [
            {"field": "album.genre", "operator": "=", "values": ["11"]},
            {"field": "album.year", "operator": ">>=", "values": ["1989"]},
        ]}})
        bad = client.post("/api/plex/libraries/abc123/7/count", json={"filters": {"match": "all", "rules": [
            {"field": "album.year", "operator": "=", "values": ["soon"]},
        ]}})
        everything = client.post("/api/plex/libraries/abc123/7/count", json={"filters": None})
        bad_section = client.get("/api/plex/libraries/abc123/x7/filters")
    assert [f["key"] for f in schema["fields"]][:3] == ["track.title", "album.genre", "album.year"]
    assert "choices_path" not in str(schema)
    assert choices.json() == [{"key": "11", "title": "Rock"}, {"key": "12", "title": "Jazz"},
                              {"key": "13", "title": "Dub"}]
    assert no_choices.status_code == 404
    assert count.json() == {"count": 10}  # genre 11 is years 1970-1999; after 1989 leaves 1990-1999
    assert bad.status_code == 422 and "must be a number" in bad.json()["detail"]
    assert everything.json() == {"count": 60}
    assert bad_section.status_code == 422


def test_playlist_job_with_filters_limit_and_replace(plex_setup):
    plex_setup.rich_tracks = [
        FakeTrack(str(1000 + i), artist=f"A{i % 9}", genres=("11",) if i % 2 else ("12",))
        for i in range(300)
    ]
    plex_setup.playlists["777"] = ["1", "2"]
    plex_setup.playlist_meta["777"] = {"title": "Mine", "summary": "hand made"}
    body = {
        "machine_identifier": "abc123", "library_key": "7", "title": "Odd rock",
        "filters": {"match": "all", "rules": [{"field": "album.genre", "operator": "=", "values": ["11"]}]},
        "limit": 100,
    }
    with TestClient(app) as client:
        job = wait_for_job(client, client.post("/api/plex/playlists", json=body).json()["job_id"])
        assert job["status"] == "done", job
        made = client.get("/api/plex/servers/abc123/playlists").json()
        replaced = wait_for_job(client, client.post(
            "/api/plex/playlists", json={**body, "limit": 20, "replace_playlist_key": job["playlist_key"]},
        ).json()["job_id"])
        refused = wait_for_job(client, client.post(
            "/api/plex/playlists", json={**body, "replace_playlist_key": "777"},
        ).json()["job_id"])
    odd = {t.key for t in plex_setup.rich_tracks if t.genres == ("11",)}
    stored = plex_setup.playlists[job["playlist_key"]]
    assert replaced["status"] == "done" and replaced["playlist_key"] == job["playlist_key"]
    assert replaced["replaced"] is True and replaced["title"] == "Odd rock"
    assert len(stored) == 20 and set(stored) <= odd
    assert made == [{"key": job["playlist_key"], "title": "Odd rock", "leaf_count": 100}]
    assert refused["status"] == "failed" and "made by this app" in refused["error"]
    assert plex_setup.playlists["777"] == ["1", "2"]


def test_path_parameters_are_validated():
    # Regression: importing pathlib.Path over fastapi.Path silently disabled these checks.
    with TestClient(app) as client:
        assert client.get("/api/plex/libraries/abc123/x7/filters").status_code == 422
        assert client.get("/api/plex/libraries/abc123/7..%2F/choices?field=a").status_code in {404, 422}


# --- cancelling and rolling cycles ------------------------------------------------


@pytest.fixture
def cycle_store(monkeypatch, tmp_path):
    from plexamp_true_random.cycle import CycleStore

    store = CycleStore(tmp_path)
    monkeypatch.setattr(main, "_cycles", store)
    return store


def test_a_running_job_can_be_cancelled(plex_setup, monkeypatch):
    import asyncio as aio

    import httpx

    async def slow(request):
        if request.method == "PUT" and request.url.path.endswith("/items"):
            await aio.sleep(5)  # long enough that the job is always still running when cancelled
        return plex_setup.handle(request)

    monkeypatch.setattr(main, "PlexClient",
                        lambda uri, token: PlexClient(uri, token, transport=httpx.MockTransport(slow)))
    with TestClient(app) as client:
        started = client.post("/api/plex/playlists",
                              json={"machine_identifier": "abc123", "library_key": "7"}).json()
        for _ in range(250):
            job = client.get(f"/api/plex/playlists/jobs/{started['job_id']}").json()
            if job["stage"] == "creating":
                break
            time.sleep(0.02)
        assert job["stage"] == "creating", job
        cancelled = client.post(f"/api/plex/playlists/jobs/{started['job_id']}/cancel").json()
        again = client.post("/api/plex/playlists",
                            json={"machine_identifier": "abc123", "library_key": "7"})
    assert cancelled["status"] == "cancelled"
    assert "The playlist is unfinished" in cancelled["error"] and "Unfinished playlists" in cancelled["error"]
    assert 0 < len(plex_setup.playlists["9000"]) < 450  # partly written, left in place
    assert again.status_code == 202  # the slot is free again
    [pending] = [w for w in main._writes.list() if w.playlist_key == "9000"]
    assert len(pending.order) == 450


def test_cancel_unknown_job(plex_setup):
    with TestClient(app) as client:
        assert client.post("/api/plex/playlists/jobs/nope/cancel").status_code == 404


def test_rolling_cycle_through_the_api(plex_setup, cycle_store):
    with TestClient(app) as client:
        started = client.post("/api/plex/playlists", json={
            "machine_identifier": "abc123", "library_key": "7", "title": "Rolling", "cycle_size": 200,
        }).json()
        first = wait_for_job(client, started["job_id"])
        assert first["status"] == "done", first
        assert (first["cycle_position"], first["cycle_total"], first["cycle_number"]) == (200, 450, 1)
        listed = client.get("/api/cycles").json()
        assert [(c["id"], c["position"], c["total"]) for c in listed] == [(first["cycle_id"], 200, 450)]
        second = wait_for_job(client, client.post(f"/api/cycles/{first['cycle_id']}/next").json()["job_id"])
        third = wait_for_job(client, client.post(f"/api/cycles/{first['cycle_id']}/next").json()["job_id"])
        assert second["playlist_key"] == third["playlist_key"] == first["playlist_key"]
        assert third["track_count"] == 50 and third["cycle_position"] == 450
        assert client.delete(f"/api/cycles/{first['cycle_id']}").json() == {"removed": True}
        assert client.get("/api/cycles").json() == []
        assert client.post(f"/api/cycles/{first['cycle_id']}/next").status_code == 404
        assert client.post("/api/cycles/../next").status_code in {404, 422}
    assert len(plex_setup.playlists[first["playlist_key"]]) == 50  # the playlist itself stays


def test_cycle_cannot_be_combined_with_other_modes(plex_setup, cycle_store):
    with TestClient(app) as client:
        for extra in ({"limit": 10}, {"replace_playlist_key": "1"}):
            response = client.post("/api/plex/playlists", json={
                "machine_identifier": "abc123", "library_key": "7", "cycle_size": 100, **extra,
            })
            assert response.status_code == 422, extra


@pytest.fixture
def preset_store(monkeypatch, tmp_path):
    from plexamp_true_random.presets import PresetStore

    store = PresetStore(tmp_path)
    monkeypatch.setattr(main, "_presets", store)
    return store


def test_presets_through_the_api(plex_setup, preset_store):
    plex_setup.rich_tracks = [FakeTrack(str(5000 + i), genres=("11",) if i % 2 else ("12",)) for i in range(120)]
    body = {
        "machine_identifier": "abc123", "library_key": "7", "title": "Rock 20", "limit": 20,
        "filters": {"match": "all", "rules": [{"field": "album.genre", "operator": "=", "values": ["11"]}]},
        "save_preset": True, "description": "Album Genre is Rock · 20 tracks",
    }
    with TestClient(app) as client:
        made = wait_for_job(client, client.post("/api/plex/playlists", json=body).json()["job_id"])
        assert made["status"] == "done" and made["preset_id"]
        [listed] = client.get("/api/presets").json()
        assert listed["id"] == made["preset_id"] and listed["playlist_key"] == made["playlist_key"]
        assert listed["description"] == "Album Genre is Rock · 20 tracks" and listed["last_track_count"] == 20
        first = list(plex_setup.playlists[made["playlist_key"]])
        again = wait_for_job(client, client.post(f"/api/presets/{made['preset_id']}/run").json()["job_id"])
        assert again["status"] == "done" and again["replaced"] is True
        assert again["playlist_key"] == made["playlist_key"]
        assert client.delete(f"/api/presets/{made['preset_id']}").json() == {"removed": True}
        assert client.post(f"/api/presets/{made['preset_id']}/run").status_code == 404
        refused = client.post("/api/plex/playlists", json={**body, "limit": None, "cycle_size": 10})
    rock = {t.key for t in plex_setup.rich_tracks if t.genres == ("11",)}
    second = plex_setup.playlists[made["playlist_key"]]
    assert set(second) <= rock and len(second) == 20 and second != first
    assert refused.status_code == 422


def test_duplicates_option_through_the_api_and_presets(plex_setup, preset_store):
    plex_setup.rich_tracks = [FakeTrack(str(7000 + i), title=f"Song {i // 2}", artist="A") for i in range(60)]
    body = {"machine_identifier": "abc123", "library_key": "7", "title": "Unique", "dedupe": "exact",
            "save_preset": True}
    with TestClient(app) as client:
        made = wait_for_job(client, client.post("/api/plex/playlists", json=body).json()["job_id"])
        assert made["status"] == "done" and made["track_count"] == 30 and made["duplicates_skipped"] == 30
        [preset] = client.get("/api/presets").json()
        assert preset["dedupe"] == "exact"
        again = wait_for_job(client, client.post(f"/api/presets/{preset['id']}/run").json()["job_id"])
        bad = client.post("/api/plex/playlists", json={**body, "dedupe": "fuzzy"})
    assert again["track_count"] == 30 and again["duplicates_skipped"] == 30
    assert bad.status_code == 422


def test_interrupted_preset_refresh_is_listed_and_finished_through_the_api(plex_setup, preset_store):
    plex_setup.rich_tracks = [FakeTrack(str(8000 + i), title=f"S{i}", artist=f"A{i % 5}") for i in range(900)]
    body = {"machine_identifier": "abc123", "library_key": "7", "title": "Daily", "save_preset": True}
    with TestClient(app) as client:
        made = wait_for_job(client, client.post("/api/plex/playlists", json=body).json()["job_id"])
        assert made["status"] == "done" and client.get("/api/unfinished").json() == []
        [preset] = client.get("/api/presets").json()
        plex_setup.fail_put_after = plex_setup._puts + 1  # the refresh breaks after clearing + 1 batch
        failed = wait_for_job(client, client.post(f"/api/presets/{preset['id']}/run").json()["job_id"])
        assert failed["status"] == "failed" and "unfinished (" in failed["error"], failed
        [pending] = client.get("/api/unfinished").json()
        assert pending["replacing"] and pending["playlist_key"] == made["playlist_key"]
        assert pending["preset_id"] == preset["id"] and pending["track_count"] == 900
        plex_setup.fail_put_after = None
        stale = preset_store.load(preset["id"])
        stale.last_track_count = None  # so the test can see the resume record the run
        preset_store.save(stale)
        done = wait_for_job(client, client.post(f"/api/unfinished/{pending['id']}/resume").json()["job_id"])
        assert done["status"] == "done" and done["kind"] == "resume" and done["track_count"] == 900
        assert client.get("/api/unfinished").json() == []
        [after] = client.get("/api/presets").json()
        missing = client.post("/api/unfinished/0123abcd/resume")
        forget_missing = client.delete("/api/unfinished/0123abcd")
    assert after["last_track_count"] == 900
    assert sorted(plex_setup.playlists[made["playlist_key"]]) == sorted(t.key for t in plex_setup.rich_tracks)
    assert missing.status_code == 404 and forget_missing.status_code == 404
