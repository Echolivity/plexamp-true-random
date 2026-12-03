"""Check a Plexamp True Random receipt on its own, without the app.

Usage:  python verify_receipt.py receipt-xxxxxxxx.json

Uses only the Python standard library and none of the app's code. It
recomputes from the receipt's own track list:

* the order fingerprint (SHA-256 of the rating keys, UTF-8, joined with "\\n")
  and that it equals the recorded order and read-back fingerprints;
* that no track appears twice;
* that the number of tracks matches the recorded counts.

It can't re-read the eligible tracks from Plex; for that, use "Check again"
in the app, which compares the playlist in Plex with the receipt.
Exit code 0 means every check passed.
"""
from __future__ import annotations

import hashlib
import json
import sys


def sha256_of(keys: list[str]) -> str:
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


def verify(receipt: dict) -> list[tuple[str, bool, str]]:
    keys = [row[0] for row in receipt["order"]]
    prints = receipt["fingerprints"]
    counts = receipt["counts"]
    order_sha = sha256_of(keys)
    results = [
        ("order fingerprint matches the track list", order_sha == prints["order_sha256"], order_sha),
        ("read-back fingerprint matches the order", prints["read_back_sha256"] == order_sha,
         prints["read_back_sha256"]),
        ("no track appears twice", len(set(keys)) == len(keys), f"{len(set(keys)):,} unique of {len(keys):,}"),
        ("track count matches the receipt", counts["in_playlist"] == len(keys), f"{len(keys):,}"),
        ("every position was compared with Plex", receipt["read_back"]["positions_compared"] == len(keys),
         f"{receipt['read_back']['positions_compared']:,}"),
    ]
    if receipt.get("kind") == "full" and "candidates" in counts:
        results.append(("every candidate track is in the playlist", counts["candidates"] == len(keys),
                        f"{counts['candidates']:,} candidates"))
    return results


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[2])
        return 2
    with open(argv[1], encoding="utf-8") as handle:
        receipt = json.load(handle)
    results = verify(receipt)
    print(f"Receipt for '{receipt['playlist']['title']}', made {receipt['created_at']}")
    for name, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name} ({detail})")
    passed = all(ok for _, ok, _ in results)
    print("All checks passed." if passed else "Some checks FAILED.")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
