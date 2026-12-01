"""Small local storage helpers shared by cycles and presets (no secrets)."""
from __future__ import annotations

import json
import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RECORD_ID = re.compile(r"[0-9a-f]{8}")


def default_data_dir() -> Path:
    """%APPDATA%\\PlexampTrueRandom on Windows; PTR_DATA_DIR overrides it."""
    override = os.environ.get("PTR_DATA_DIR")
    if override:
        return Path(override)
    base = os.environ.get("APPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "PlexampTrueRandom"


def new_id() -> str:
    return secrets.token_hex(4)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class JsonRecords:
    """One JSON file per record in ``root/folder``, written atomically."""

    def __init__(self, root: Path, folder: str) -> None:
        self.root = root
        self.folder = folder

    def path(self, record_id: str) -> Path:
        if not RECORD_ID.fullmatch(record_id):
            raise KeyError(record_id)  # also keeps paths inside the folder
        return self.root / self.folder / f"{record_id}.json"

    def write(self, record_id: str, data: dict[str, Any]) -> None:
        path = self.path(record_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)  # never leave a half-written record behind

    def read(self, record_id: str) -> dict[str, Any]:
        try:
            return json.loads(self.path(record_id).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise KeyError(record_id) from exc

    def ids(self) -> list[str]:
        folder = self.root / self.folder
        if not folder.is_dir():
            return []
        return [p.stem for p in folder.glob("*.json") if RECORD_ID.fullmatch(p.stem)]

    def delete(self, record_id: str) -> None:
        try:
            self.path(record_id).unlink()
        except FileNotFoundError as exc:
            raise KeyError(record_id) from exc
