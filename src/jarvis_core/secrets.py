"""Encryption at rest for subscriber-provided webhook signing secrets."""

from __future__ import annotations

import base64
import os
import stat
from contextlib import suppress
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import ConfigurationError

_AAD = b"jarvis-core:webhook-secret:v1"
_NONCE_BYTES = 12


class SecretBox:
    """AES-256-GCM wrapper backed by a local 0600 key file or env-provided key."""

    def __init__(self, key_path: Path, key_b64: str | None = None) -> None:
        self._key_path = key_path
        self._explicit_key = key_b64
        self._key: bytes | None = None

    def load(self) -> None:
        if self._key is not None:
            return
        if self._explicit_key:
            key = self._decode_key(self._explicit_key)
        elif self._key_path.exists():
            key = self._decode_key(self._key_path.read_text(encoding="ascii").strip())
            with suppress(OSError):
                os.chmod(self._key_path, 0o600)
        else:
            key = os.urandom(32)
            self._key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with suppress(OSError):
                os.chmod(self._key_path.parent, 0o700)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                descriptor = os.open(self._key_path, flags, 0o600)
            except FileExistsError:
                key = self._decode_key(self._key_path.read_text(encoding="ascii").strip())
            else:
                with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                    handle.write(base64.b64encode(key).decode("ascii") + "\n")
        self._key = key

    @staticmethod
    def _decode_key(value: str) -> bytes:
        try:
            key = base64.b64decode(value, validate=True)
        except Exception as exc:  # noqa: BLE001 - normalized config error
            raise ConfigurationError("JARVIS_SECRET_KEY must be base64-encoded") from exc
        if len(key) != 32:
            raise ConfigurationError("JARVIS_SECRET_KEY must decode to exactly 32 bytes")
        return key

    @property
    def key(self) -> bytes:
        if self._key is None:
            raise RuntimeError("SecretBox.load() must be called before use")
        return self._key

    def encrypt(self, plaintext: str) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(self.key).encrypt(nonce, plaintext.encode("utf-8"), _AAD)
        return nonce + ciphertext

    def decrypt(self, blob: bytes) -> str:
        if len(blob) <= _NONCE_BYTES:
            raise ValueError("Encrypted secret is truncated")
        nonce, ciphertext = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
        return AESGCM(self.key).decrypt(nonce, ciphertext, _AAD).decode("utf-8")

    def file_permissions_are_safe(self) -> bool:
        try:
            mode = stat.S_IMODE(self._key_path.stat().st_mode)
        except OSError:
            return False
        return mode & 0o077 == 0
