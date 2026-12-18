"""Application-layer envelope encryption for CMS credentials using Fernet (AES-128-CBC + HMAC-SHA256)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_PREFIX = "enc:v1:"


def _get_fernet() -> Fernet | None:
    raw_key = (os.environ.get("CREDENTIALS_ENCRYPTION_KEY") or "").strip()
    if not raw_key:
        return None
    # Accept either a valid 44-char urlsafe base64 Fernet key or derive one via SHA-256
    try:
        return Fernet(raw_key.encode("utf-8"))
    except Exception:
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode("utf-8")).digest())
        return Fernet(derived)


def encrypt_credentials(creds: dict[str, Any]) -> str:
    """Encrypts a credentials dict into an `enc:v1:` token if CREDENTIALS_ENCRYPTION_KEY is set, else JSON."""
    plaintext = json.dumps(creds, ensure_ascii=False)
    f = _get_fernet()
    if f is None:
        raise RuntimeError("CREDENTIALS_ENCRYPTION_KEY is required to encrypt credentials")
    token = f.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{_PREFIX}{token}"


def decrypt_credentials(raw: str | None) -> dict[str, Any] | None:
    """Decrypts `enc:v1:` payloads transparently, with backward-compatible fallback for plaintext JSON."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith(_PREFIX):
        f = _get_fernet()
        if f is None:
            raise RuntimeError("Encrypted credentials found but CREDENTIALS_ENCRYPTION_KEY is not set")
        try:
            decrypted = f.decrypt(text[len(_PREFIX):].encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError("Failed to decrypt credentials with CREDENTIALS_ENCRYPTION_KEY") from exc
        return json.loads(decrypted)
    # Backward-compatible plaintext JSON fallback
    return json.loads(text)
