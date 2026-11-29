"""Tests for Windows-only secret storage policy."""
import pytest

from plexamp_true_random.secure_store import WindowsCredentialStore


class FakeWindowsBackend:
    __module__ = "keyring.backends.Windows"

    def __init__(self):
        self.values = {}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.values[(service, account)] = value

    def delete_password(self, service, account):
        self.values.pop((service, account), None)


def test_store_round_trip_with_windows_backend():
    backend = FakeWindowsBackend()
    store = WindowsCredentialStore(backend=backend)
    store.set_secret("plex-token", "secret-value")
    assert store.get_secret("plex-token") == "secret-value"
    store.delete_secret("plex-token")
    assert store.get_secret("plex-token") is None


def test_store_rejects_non_windows_backend():
    class UnsafeBackend(FakeWindowsBackend):
        __module__ = "keyring.backends.fail"

    with pytest.raises(RuntimeError, match="non-Windows"):
        WindowsCredentialStore(backend=UnsafeBackend())
