"""Encryption at rest for secrets kept in the database (signing keys, TOTP seeds, credentials).

The master key comes from ECHOBOOK_SECRET_KEY, or from `<data_dir>/secret.key`, which is created on
first start. Every replica must use the same key: set ECHOBOOK_SECRET_KEY when there is more than
one. Values are sealed with AES-256-GCM under a key derived with HKDF, and the purpose is bound in
as associated data, so a value sealed for one purpose can't be opened as another.
"""

import base64
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "v1:"


class SecretBox:
    def __init__(self, master_key: bytes) -> None:
        if len(master_key) < 32:
            raise ValueError("the secret key must be at least 32 bytes")
        hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"echobook-secretbox-v1")
        self._aead = AESGCM(hkdf.derive(master_key))
        # Names the key without revealing it (a separate one-way derivation), so a backup can say
        # which key its sealed values need.
        hkdf = HKDF(algorithm=hashes.SHA256(), length=16, salt=None, info=b"echobook-key-id-v1")
        self.fingerprint = hkdf.derive(master_key).hex()

    def seal(self, plaintext: bytes, purpose: str) -> str:
        nonce = os.urandom(12)
        sealed = self._aead.encrypt(nonce, plaintext, purpose.encode())
        return PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode()

    def open(self, token: str, purpose: str) -> bytes:
        if not token.startswith(PREFIX):
            raise ValueError("unknown secret format")
        raw = base64.urlsafe_b64decode(token[len(PREFIX) :])
        return self._aead.decrypt(raw[:12], raw[12:], purpose.encode())


def load_master_key(configured: str | None, data_dir: Path) -> bytes:
    """The configured key (any string of 32+ characters), else the key file, made if missing."""
    if configured:
        key = configured.encode()
        if len(key) < 32:
            raise ValueError("ECHOBOOK_SECRET_KEY must be at least 32 characters")
        return key
    path = data_dir / "secret.key"
    if not path.exists():
        data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    return path.read_text().strip().encode()
