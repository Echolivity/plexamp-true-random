"""Verification receipts: a record of each verified playlist that can be checked later.

A receipt is written only after a playlist has been written *and* read back
with every position matching. It records:

* what was eligible (the tracks Plex listed for the library and filters),
  which repeats were skipped and whether a sample was taken;
* coverage checks computed from the actual data, not assumed: no track twice,
  and for a full shuffle, every candidate exactly once; for a sample, the
  right number of tracks, all drawn from the candidates;
* the outcome of the read-back: how many positions were compared;
* SHA-256 fingerprints, so the lists can be compared without the lists:
  each is the SHA-256 of the rating keys as UTF-8, joined with ``\\n``
  (no trailing newline). The eligible and candidate fingerprints use the keys
  in ascending numeric order; the order and read-back fingerprints use
  playlist order;
* the full order, with titles and artists where known.

``recheck`` reads a playlist back from Plex again, at any later time, and
compares it with the receipt. Receipts hold rating keys, titles and artists,
never tokens. Only the newest ``KEEP`` receipts are kept.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import __version__
from .storage import JsonRecords, new_id, now

KEEP = 30
RANDOMNESS = {
    "algorithm": "Fisher–Yates shuffle",
    "source": "Python secrets.randbelow (the operating system's cryptographically secure generator)",
}


def fingerprint(keys: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


def _numeric(keys: Iterable[str]) -> list[str]:
    return sorted(keys, key=lambda k: (len(k), k))  # numeric order for digit strings


def coverage(
    eligible: Sequence[str], candidates: Sequence[str], order: Sequence[str], *,
    limit: int | None, repeats_skipped: bool = False,
) -> dict[str, Any]:
    """Counts, checks and fingerprints for one shuffle, computed from the data itself.

    ``eligible`` are the tracks Plex listed; ``candidates`` are those left after
    skipping repeats (the same as ``eligible`` when none are skipped); ``order``
    is what is written to the playlist. Unless repeats were skipped, every
    eligible track must be a candidate.
    """
    candidate_set = set(candidates)
    unique = len(set(order)) == len(order)
    checks: dict[str, Any] = {
        "eligible_listed_once": len(set(eligible)) == len(eligible),
        "no_duplicates": unique,
        "candidates_from_eligible": candidate_set <= set(eligible),
    }
    if not repeats_skipped:
        checks["every_eligible_track_is_a_candidate"] = (
            len(candidates) == len(eligible) and candidate_set == set(eligible)
        )
    if limit is None:
        checks["every_candidate_exactly_once"] = unique and set(order) == candidate_set and len(order) == len(candidates)
    else:
        checks["sample_size_correct"] = len(order) == min(limit, len(candidates))
        checks["sample_from_candidates"] = set(order) <= candidate_set
    return {
        "counts": {"eligible": len(eligible), "candidates": len(candidates), "in_playlist": len(order)},
        "checks": checks,
        "fingerprints": {
            "eligible_sha256": fingerprint(_numeric(eligible)),
            "candidates_sha256": fingerprint(_numeric(candidates)),
            "order_sha256": fingerprint(order),
        },
    }


@dataclass
class ReceiptSummary:
    id: str
    created_at: str
    title: str
    playlist_key: str
    track_count: int
    kind: str
    all_checks_passed: bool


def build(
    *,
    title: str,
    playlist_key: str,
    machine_identifier: str,
    library_key: str | None,
    kind: str,
    selection: dict[str, Any],
    cover: dict[str, Any] | None,
    order: Sequence[str],
    readback_sha256: str,
    positions_checked: int,
    labels: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    """Assemble a receipt. ``kind`` is "full", "sample" or "resumed"."""
    readback = {
        "positions_compared": positions_checked,
        "every_position_matches": positions_checked == len(order)
        and readback_sha256 == fingerprint(order),
        "read_back_sha256": readback_sha256,
    }
    checks = dict(cover["checks"]) if cover else {"no_duplicates": len(set(order)) == len(order)}
    checks["every_position_matches"] = readback["every_position_matches"]
    rows = [[key, *(labels[i] if i < len(labels) else ("", ""))] for i, key in enumerate(order)]
    return {
        "receipt_version": 1,
        "id": new_id(),
        "created_at": now(),
        "app_version": __version__,
        "playlist": {"title": title, "key": playlist_key, "server": machine_identifier, "library_key": library_key},
        "kind": kind,
        "selection": selection,
        "randomness": RANDOMNESS,
        "counts": (cover["counts"] if cover else {"in_playlist": len(order)}),
        "checks": checks,
        "all_checks_passed": all(v is True for v in checks.values()),
        "fingerprints": {**(cover["fingerprints"] if cover else {"order_sha256": fingerprint(order)}),
                         "read_back_sha256": readback_sha256},
        "read_back": {"positions_compared": positions_checked},
        "order": rows,
    }


class ReceiptStore:
    def __init__(self, root: Path) -> None:
        self._full = JsonRecords(root, "receipts")
        self._index = JsonRecords(root, "receipt-index")

    def save(self, receipt: dict[str, Any]) -> ReceiptSummary:
        summary = ReceiptSummary(
            id=receipt["id"], created_at=receipt["created_at"], title=receipt["playlist"]["title"],
            playlist_key=receipt["playlist"]["key"], track_count=len(receipt["order"]),
            kind=receipt["kind"], all_checks_passed=receipt["all_checks_passed"],
        )
        self._full.write(summary.id, receipt)
        self._index.write(summary.id, summary.__dict__)
        for old in self.list()[KEEP:]:
            self.delete(old.id)
        return summary

    def list(self) -> list[ReceiptSummary]:
        found = []
        for record_id in self._index.ids():
            try:
                found.append(ReceiptSummary(**self._index.read(record_id)))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(found, key=lambda s: s.created_at, reverse=True)

    def load(self, receipt_id: str) -> dict[str, Any]:
        return self._full.read(receipt_id)

    def path(self, receipt_id: str) -> Path:
        path = self._full.path(receipt_id)
        if not path.is_file():
            raise KeyError(receipt_id)
        return path

    def delete(self, receipt_id: str) -> None:
        for records in (self._full, self._index):
            try:
                records.delete(receipt_id)
            except KeyError:
                pass


def csv_text(receipt: dict[str, Any]) -> str:
    import csv
    import io

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["position", "rating_key", "title", "artist"])
    for position, (key, title, artist) in enumerate(receipt["order"], start=1):
        writer.writerow([position, key, title, artist])
    return out.getvalue()


class ItemReader(Protocol):
    def iter_playlist_item_keys(self, playlist_key: str) -> AsyncIterator[str]: ...


async def recheck(client: ItemReader, receipt: dict[str, Any]) -> tuple[bool, str]:
    """Read the playlist back from Plex now and compare it with the receipt."""
    expected = [row[0] for row in receipt["order"]]
    stored = [key async for key in client.iter_playlist_item_keys(receipt["playlist"]["key"])]
    if stored == expected:
        return True, (f"Still matches: all {len(expected):,} positions are as recorded "
                      f"(fingerprint {fingerprint(stored)[:12]}…).")
    for index, (want, got) in enumerate(zip(expected, stored, strict=False)):
        if want != got:
            return False, f"Changed since it was made: position {index + 1:,} now holds a different track."
    return False, f"Changed since it was made: it now has {len(stored):,} tracks instead of {len(expected):,}."
