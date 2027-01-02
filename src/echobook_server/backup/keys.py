"""Sealed secrets in backups.

Backups copy sealed values (SecretBox tokens) as they are: nothing is ever opened to write a
backup, so a backup never holds a secret in plain text. The manifest names the key the values are
sealed under by its fingerprint (a one-way derivation of the key), and a restore checks that the
server's key has the same fingerprint before it loads anything.

Moving to a new key is the re-key path: give the restore the old key, and every sealed value
listed in SEALED_FIELDS is opened with the old key and sealed again with the new one, in memory,
as the rows load. Add a field here whenever new code seals a value (a test checks the purpose of
every `seal()` call in the code against this list).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag

from ..imports.connections import IMPORT_SECRETS_PURPOSE
from ..security.crypto import PREFIX, SecretBox
from ..services.auth import SIGNING_KEY_SETTING, SIGNING_PURPOSE, TOTP_PURPOSE
from ..services.catalogs import PATRON_KEY, PATRON_PURPOSE
from ..services.tts import API_KEY_PURPOSE as TTS_KEY_PURPOSE
from ..storage.backends import SECRETS_PURPOSE
from .archive import BackupError


class WrongSecretKey(BackupError):
    pass


@dataclass(frozen=True)
class SealedField:
    table: str
    column: str
    purpose: str
    path: tuple[str, ...] = ()  # keys into a JSON column
    when: Callable[[dict[str, Any]], bool] | None = None


SEALED_FIELDS: tuple[SealedField, ...] = (
    SealedField("storage_location", "secrets_sealed", SECRETS_PURPOSE),
    SealedField("tts_provider", "api_key_sealed", TTS_KEY_PURPOSE),
    SealedField("import_connection", "secrets_sealed", IMPORT_SECRETS_PURPOSE),
    SealedField("credential", "secret", TOTP_PURPOSE, when=lambda row: row["kind"] == "totp"),
    SealedField(
        "server_setting",
        "value",
        SIGNING_PURPOSE,
        path=("sealed",),
        when=lambda row: row["key"] == SIGNING_KEY_SETTING,
    ),
    SealedField(
        "server_setting",
        "value",
        PATRON_PURPOSE,
        path=("sealed",),
        when=lambda row: row["key"] == PATRON_KEY,
    ),
)

PURPOSES = frozenset(f.purpose for f in SEALED_FIELDS)


def check_key(fingerprint: str, box: SecretBox, old_box: SecretBox | None) -> "Rekeyer | None":
    """Nothing to do when the server's key is the backup's. With a different key, the old key
    must be given (and be the backup's); the rows are then re-sealed as they load."""
    if fingerprint == box.fingerprint:
        return None
    if old_box is None:
        raise WrongSecretKey(
            "this backup's secrets are sealed with a different secret key than this server's "
            "(ECHOBOOK_SECRET_KEY or <data dir>/secret.key). Restore with the key the backup "
            "was made with, or pass it with --old-secret-key-file to re-seal the secrets "
            "under this server's key."
        )
    if old_box.fingerprint != fingerprint:
        raise WrongSecretKey("the old secret key you gave isn't the one this backup was made with")
    return Rekeyer(old_box, box)


class Rekeyer:
    def __init__(self, old: SecretBox, new: SecretBox) -> None:
        self.old = old
        self.new = new
        self.resealed = 0

    def apply(self, table: str, row: dict[str, Any]) -> dict[str, Any]:
        handled: set[str] = set()
        for field in SEALED_FIELDS:
            if field.table != table or (field.when is not None and not field.when(row)):
                continue
            handled.add(field.column)
            row[field.column] = self._reseal_at(row[field.column], field.path, field.purpose)
        for column, value in row.items():
            if column not in handled:
                self._refuse_unknown(table, column, value)
        return row

    def _reseal_at(self, value: Any, path: tuple[str, ...], purpose: str) -> Any:
        if value is None:
            return None
        if not path:
            return self._reseal(value, purpose)
        if not isinstance(value, dict) or path[0] not in value:
            return value
        copy = dict(value)
        copy[path[0]] = self._reseal_at(value[path[0]], path[1:], purpose)
        return copy

    def _reseal(self, token: str, purpose: str) -> str:
        plaintext = self.old.open(token, purpose)
        self.resealed += 1
        return self.new.seal(plaintext, purpose)

    def _refuse_unknown(self, table: str, column: str, value: Any) -> None:
        """A value sealed under the old key that SEALED_FIELDS doesn't list would be left
        unreadable: stop rather than restore it."""
        if isinstance(value, dict):
            for item in value.values():
                self._refuse_unknown(table, column, item)
        elif isinstance(value, list):
            for item in value:
                self._refuse_unknown(table, column, item)
        elif isinstance(value, str) and value.startswith(PREFIX):
            for purpose in PURPOSES:
                try:
                    self.old.open(value, purpose)
                except (InvalidTag, ValueError):
                    continue
                raise WrongSecretKey(
                    f"{table}.{column} holds a sealed value that the re-key doesn't know: "
                    "add it to SEALED_FIELDS in backup/keys.py"
                )
