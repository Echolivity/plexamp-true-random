"""Keep every test's on-disk records in a temporary folder, never the real data folder."""
from __future__ import annotations

import pytest

from plexamp_true_random import main
from plexamp_true_random.cycle import CycleStore
from plexamp_true_random.presets import PresetStore
from plexamp_true_random.writes import WriteStore


@pytest.fixture(autouse=True)
def isolated_records(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_cycles", CycleStore(tmp_path))
    monkeypatch.setattr(main, "_presets", PresetStore(tmp_path))
    monkeypatch.setattr(main, "_writes", WriteStore(tmp_path))


@pytest.fixture(autouse=True)
def isolated_receipts(monkeypatch, tmp_path):
    from plexamp_true_random.receipts import ReceiptStore

    monkeypatch.setattr(main, "_receipts", ReceiptStore(tmp_path))
