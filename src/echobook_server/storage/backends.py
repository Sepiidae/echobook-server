"""Build OpenDAL operators from storage locations, and check that they work."""

import uuid
from pathlib import Path
from typing import Any

import opendal

from ..models import StorageKind, StorageLocation
from ..security.crypto import SecretBox

SECRETS_PURPOSE = "storage-secrets"


class StorageConfigError(ValueError):
    """The settings for a location are wrong. The message is safe to show to an admin."""


def validate_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """The settings to store for a kind, checked and normalised."""
    if kind == StorageKind.FS:
        root = str(config.get("root", "")).strip()
        if not root or not Path(root).is_absolute():
            raise StorageConfigError("a filesystem location needs an absolute root path")
        if set(config) - {"root"}:
            raise StorageConfigError("a filesystem location takes only a root path")
        return {"root": str(Path(root))}
    raise StorageConfigError(f"storage of kind '{kind}' isn't supported yet")


def operator(location: StorageLocation, box: SecretBox) -> opendal.AsyncOperator:
    if location.kind == StorageKind.FS:
        return opendal.AsyncOperator("fs", root=location.config["root"])
    raise StorageConfigError(f"storage of kind '{location.kind}' isn't supported yet")


async def probe(op: opendal.AsyncOperator) -> str | None:
    """Write, read back and delete a small file. None if that works, else what went wrong."""
    path = f".echobook-probe-{uuid.uuid4().hex}"
    payload = b"echobook storage check"
    try:
        await op.write(path, payload)
        if bytes(await op.read(path)) != payload:
            return "a file read back differently from how it was written"
        await op.delete(path)
    except Exception as exc:  # any backend error means the location can't be used
        return f"{type(exc).__name__}: {exc}"[:500]
    return None
