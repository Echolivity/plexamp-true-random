"""Smoke tests for the local landing page. No Plex server is needed."""
from fastapi.testclient import TestClient

from plexamp_true_random.main import app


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
