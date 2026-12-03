"""Verification receipts: coverage checks, fingerprints, storage and re-checking."""
from __future__ import annotations

import hashlib
import json

import pytest
from fake_plex import FakePlexServer, FakeTrack
from fastapi.testclient import TestClient
from test_main_page import plex_setup, wait_for_job  # noqa: F401 - plex_setup is a fixture

from plexamp_true_random import main, playlist
from plexamp_true_random.main import app
from plexamp_true_random.playlist import (
    CoverageError,
    PlaylistOptions,
    create_shuffled_playlist,
)
from plexamp_true_random.plex.client import PlexClient
from plexamp_true_random.receipts import (
    KEEP,
    ReceiptStore,
    build,
    coverage,
    csv_text,
    fingerprint,
)


def test_fingerprint_is_sha256_of_keys_joined_by_newlines():
    assert fingerprint(["10", "2"]) == hashlib.sha256(b"10\n2").hexdigest()


def test_full_shuffle_coverage_passes_and_uses_numeric_order_for_sets():
    cover = coverage(["10", "9", "100"], ["10", "9", "100"], ["100", "9", "10"], limit=None)
    assert all(cover["checks"].values()) and cover["counts"] == {"eligible": 3, "candidates": 3, "in_playlist": 3}
    assert cover["fingerprints"]["eligible_sha256"] == fingerprint(["9", "10", "100"])
    assert cover["fingerprints"]["order_sha256"] == fingerprint(["100", "9", "10"])


@pytest.mark.parametrize(("order", "failing"), [
    (["1", "2", "2"], {"no_duplicates", "every_candidate_exactly_once"}),
    (["1", "2"], {"every_candidate_exactly_once"}),
    (["1", "2", "4"], {"every_candidate_exactly_once"}),
])
def test_coverage_catches_repeats_and_omissions(order, failing):
    checks = coverage(["1", "2", "3"], ["1", "2", "3"], order, limit=None)["checks"]
    assert {k for k, ok in checks.items() if not ok} == failing


def test_sample_and_repeat_skipping_coverage():
    ok = coverage(["1", "2", "3", "4"], ["1", "3", "4"], ["4", "1"], limit=2, repeats_skipped=True)["checks"]
    assert all(ok.values()) and "every_candidate_exactly_once" not in ok
    lost = coverage(["1", "2", "3", "4"], ["1", "3", "4"], ["4", "1"], limit=2)["checks"]
    assert lost["every_eligible_track_is_a_candidate"] is False  # a track vanished without repeat skipping
    bad = coverage(["1", "2", "3", "4"], ["1", "3", "4"], ["4", "2"], limit=2, repeats_skipped=True)["checks"]
    assert bad["sample_from_candidates"] is False


def library(n: int) -> list[FakeTrack]:
    return [FakeTrack(str(30_000 + i), title=f"Song {i}", artist=f"A{i % 4}") for i in range(n)]


def client_for(server):
    return PlexClient("http://localhost:32400", "t", transport=server.transport(), page_size=100)


@pytest.mark.asyncio
async def test_written_playlist_carries_what_the_receipt_needs():
    server = FakePlexServer(rich_tracks=library(250))
    async with client_for(server) as plex:
        made = await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7", title="R",
                                              options=PlaylistOptions(limit=100))
    stored = server.playlists[made.playlist_key]
    assert list(made.order) == stored and made.positions_checked == 100
    assert made.readback_sha256 == fingerprint(stored) == made.cover["fingerprints"]["order_sha256"]
    titles = {t.key: t.title for t in server.rich_tracks}
    assert [title for title, _ in made.labels] == [titles[k] for k in stored]
    receipt = build(title=made.title, playlist_key=made.playlist_key, machine_identifier="abc123",
                    library_key="7", kind="sample", selection={}, cover=made.cover, order=made.order,
                    readback_sha256=made.readback_sha256, positions_checked=made.positions_checked,
                    labels=made.labels)
    assert receipt["all_checks_passed"] and receipt["counts"]["eligible"] == 250


@pytest.mark.asyncio
async def test_a_failed_coverage_check_stops_before_anything_is_written(monkeypatch):
    server = FakePlexServer(rich_tracks=library(50))
    monkeypatch.setattr(playlist, "shuffle_tracks", lambda tracks, randbelow=None: list(tracks)[1:])
    async with client_for(server) as plex:
        with pytest.raises(CoverageError, match="every_eligible_track_is_a_candidate"):
            await create_shuffled_playlist(plex, machine_identifier="abc123", library_key="7", title="X")
    assert server.playlists == {}


def test_receipt_for_a_mismatched_read_back_does_not_pass():
    receipt = build(title="t", playlist_key="1", machine_identifier="m", library_key=None, kind="full",
                    selection={}, cover=None, order=["1", "2"], readback_sha256=fingerprint(["2", "1"]),
                    positions_checked=2)
    assert receipt["checks"]["every_position_matches"] is False and not receipt["all_checks_passed"]


def test_store_keeps_only_the_newest_receipts(tmp_path):
    store = ReceiptStore(tmp_path)
    for i in range(KEEP + 3):
        receipt = build(title=f"P{i}", playlist_key="1", machine_identifier="m", library_key=None,
                        kind="full", selection={}, cover=None, order=["1"],
                        readback_sha256=fingerprint(["1"]), positions_checked=1)
        receipt["created_at"] = f"2026-12-03T10:{i:02d}:00+00:00"
        store.save(receipt)
    kept = store.list()
    assert len(kept) == KEEP and kept[0].title == f"P{KEEP + 2}" and kept[-1].title == "P3"


def test_csv_has_one_row_per_position():
    receipt = {"order": [["5", "Exodus", "Bob Marley"], ["7", "Comma, inside", ""]]}
    assert csv_text(receipt) == 'position,rating_key,title,artist\r\n1,5,Exodus,Bob Marley\r\n2,7,"Comma, inside",\r\n'


# --- through the app -----------------------------------------------------------

def test_receipt_download_csv_and_recheck(plex_setup):  # noqa: F811
    plex_setup.rich_tracks = library(300)
    body = {"machine_identifier": "abc123", "library_key": "7", "title": "Checked", "dedupe": "artist"}
    with TestClient(app) as client:
        job = wait_for_job(client, client.post("/api/plex/playlists", json=body).json()["job_id"])
        assert job["status"] == "done" and job["receipt_id"]
        [summary] = client.get("/api/receipts").json()
        assert summary["id"] == job["receipt_id"] and summary["all_checks_passed"] and summary["track_count"] == 4
        receipt = client.get(f"/api/receipts/{job['receipt_id']}").json()
        csv = client.get(f"/api/receipts/{job['receipt_id']}/csv")
        ok = wait_for_job(client, client.post(f"/api/receipts/{job['receipt_id']}/recheck").json()["job_id"])
        plex_setup.playlists[job["playlist_key"]].reverse()
        changed = wait_for_job(client, client.post(f"/api/receipts/{job['receipt_id']}/recheck").json()["job_id"])
        del plex_setup.playlists[job["playlist_key"]]
        gone = wait_for_job(client, client.post(f"/api/receipts/{job['receipt_id']}/recheck").json()["job_id"])
        missing = client.get("/api/receipts/0123abcd")
    assert receipt["counts"] == {"eligible": 300, "candidates": 4, "in_playlist": 4}
    assert receipt["selection"]["repeats"] == "artist" and receipt["kind"] == "full"
    assert receipt["checks"]["every_candidate_exactly_once"] and receipt["checks"]["every_position_matches"]
    assert "token" not in json.dumps(receipt).lower()
    assert csv.text.startswith("﻿position,rating_key,title,artist") and csv.text.count("\r\n") == 5
    assert ok["check_ok"] is True and "Still matches" in ok["check_message"]
    assert changed["check_ok"] is False and "position 1" in changed["check_message"]
    assert gone["check_ok"] is False and "no longer exists" in gone["check_message"]
    assert missing.status_code == 404


def test_a_finished_unfinished_playlist_gets_a_resumed_receipt(plex_setup):  # noqa: F811
    plex_setup.rich_tracks = library(700)
    with TestClient(app) as client:
        plex_setup.fail_put_after = 1
        failed = wait_for_job(client, client.post("/api/plex/playlists", json={
            "machine_identifier": "abc123", "library_key": "7", "title": "Later"}).json()["job_id"])
        assert failed["status"] == "failed" and failed["receipt_id"] is None
        assert client.get("/api/receipts").json() == []  # no receipt without a verified playlist
        plex_setup.fail_put_after = None
        [pending] = client.get("/api/unfinished").json()
        done = wait_for_job(client, client.post(f"/api/unfinished/{pending['id']}/resume").json()["job_id"])
        receipt = client.get(f"/api/receipts/{done['receipt_id']}").json()
    assert receipt["kind"] == "resumed" and receipt["all_checks_passed"]
    assert receipt["counts"]["eligible"] == 700 and receipt["checks"]["every_candidate_exactly_once"]
    assert main._receipts.list()[0].kind == "resumed"


def test_standalone_checker_passes_a_real_receipt_and_catches_tampering(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "tools" / "verify_receipt.py"
    order = [str(100 + i) for i in range(50)]
    cover = coverage(order, order, order, limit=None)
    receipt = build(title="Tool", playlist_key="1", machine_identifier="m", library_key="7", kind="full",
                    selection={}, cover=cover, order=order, readback_sha256=fingerprint(order),
                    positions_checked=50)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(receipt), encoding="utf-8")
    receipt["order"][3], receipt["order"][4] = receipt["order"][4], receipt["order"][3]  # tampered order
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(receipt), encoding="utf-8")
    ok = subprocess.run([sys.executable, "-I", str(script), str(good)], check=False, capture_output=True, text=True)
    fail = subprocess.run([sys.executable, "-I", str(script), str(bad)], check=False, capture_output=True, text=True)
    assert ok.returncode == 0 and "All checks passed." in ok.stdout and "FAIL" not in ok.stdout
    assert fail.returncode == 1 and "FAIL  order fingerprint" in fail.stdout
