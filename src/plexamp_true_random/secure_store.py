"""Windows Credential Manager storage for Plex secrets.

The Windows keyring backend stores generic credentials using Windows
Credential Manager, whose secrets are protected by Windows DPAPI.
No plaintext fallback is permitted.
"""
from __future__ import annotations

import sys

SERVICE_NAME = "Echolivity.PlexampTrueRandom"


class WindowsCredentialStore:
    def __init__(self, backend=None) -> None:
        if sys.platform != "win32" and backend is None:
            raise RuntimeError("Plex credentials can only be persisted on Windows")
        if backend is None:
            try:
                from keyring.backends.Windows import WinVaultKeyring
                backend = WinVaultKeyring()
            except Exception as exc:
                raise RuntimeError("Windows Credential Manager is unavailable") from exc
        if not backend.__class__.__module__.startswith("keyring.backends.Windows"):
            raise RuntimeError("Refusing to store Plex secrets in a non-Windows keyring backend")
        self._backend = backend

    def get_secret(self, account: str) -> str | None:
        return self._backend.get_password(SERVICE_NAME, account)

    def set_secret(self, account: str, value: str) -> None:
        self._backend.set_password(SERVICE_NAME, account, value)

    def delete_secret(self, account: str) -> None:
        try:
            self._backend.delete_password(SERVICE_NAME, account)
        except Exception as exc:
            # Missing credentials are treated as already deleted; backend errors
            # are intentionally not swallowed by the caller.
            if exc.__class__.__name__ not in {"PasswordDeleteError"}:
                raise
