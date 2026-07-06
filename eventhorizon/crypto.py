"""Symmetric encryption for secrets stored at rest (room passwords)."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    """Thin wrapper over Fernet for encrypting/decrypting stored passwords."""

    def __init__(self, key: str) -> None:
        # Fernet validates the key format (32 url-safe base64 bytes) here.
        self._fernet = Fernet(key.encode() if isinstance(key, str) else key)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken:
            # A key rotation or corrupted value: treat as "no usable secret".
            return None
