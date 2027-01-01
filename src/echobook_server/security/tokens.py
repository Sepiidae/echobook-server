"""Access tokens (EdDSA JWTs) and the short-lived ticket between password and MFA.

The Ed25519 signing key is kept in the database (sealed with the master key), so every replica
signs and checks with the same key.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..db import utcnow, uuid7

ISSUER = "echobook"
AUDIENCE = "echobook-api"
ACCESS_TTL = timedelta(minutes=15)
MFA_TTL = timedelta(minutes=5)

TokenType = Literal["access", "mfa"]


class InvalidToken(Exception):
    pass


@dataclass(frozen=True)
class Claims:
    user_id: uuid.UUID
    token_type: TokenType
    token_id: str
    extra: dict[str, Any]


class TokenIssuer:
    def __init__(self, private_key: Ed25519PrivateKey, key_id: str) -> None:
        self._private = private_key
        self._public = private_key.public_key()
        self.key_id = key_id

    @classmethod
    def generate(cls) -> "TokenIssuer":
        return cls(Ed25519PrivateKey.generate(), uuid7().hex[:16])

    def private_bytes(self) -> bytes:
        return self._private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )

    @classmethod
    def from_private_bytes(cls, raw: bytes, key_id: str) -> "TokenIssuer":
        return cls(Ed25519PrivateKey.from_private_bytes(raw), key_id)

    def issue(
        self, user_id: uuid.UUID, token_type: TokenType, extra: dict[str, str] | None = None
    ) -> tuple[str, int]:
        """A signed token and its lifetime in seconds. `extra` claims go under `ext`."""
        ttl = ACCESS_TTL if token_type == "access" else MFA_TTL
        now = utcnow()
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": str(user_id),
            "typ": token_type,
            "jti": uuid7().hex,
            "iat": now,
            "exp": now + ttl,
        }
        if extra:
            claims["ext"] = extra
        token = jwt.encode(claims, self._private, algorithm="EdDSA", headers={"kid": self.key_id})
        return token, int(ttl.total_seconds())

    def verify(self, token: str, expected: TokenType) -> Claims:
        try:
            claims = jwt.decode(
                token,
                self._public,
                algorithms=["EdDSA"],
                audience=AUDIENCE,
                issuer=ISSUER,
                options={"require": ["exp", "iat", "sub", "typ", "jti"]},
            )
            if claims["typ"] != expected:
                raise InvalidToken("wrong token type")
            extra = claims.get("ext") or {}
            return Claims(uuid.UUID(claims["sub"]), expected, claims["jti"], dict(extra))
        except (jwt.PyJWTError, ValueError, KeyError) as exc:
            raise InvalidToken(str(exc)) from None
