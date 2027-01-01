"""Portable values: how each column type is written to, and read back from, JSON.

A column's kind is decided from its SQLAlchemy type, so new tables need nothing here unless they
use a type this module doesn't know (a test checks every column in the metadata).

| kind     | JSON                                   |
|----------|----------------------------------------|
| uuid     | "0190c1f0-...", canonical hyphenated   |
| datetime | "2027-01-01T03:00:00.123456+00:00", UTC |
| json     | the value itself                       |
| bytes    | base64 (standard alphabet, padded)     |
| decimal  | "12.50", as text                       |
| date     | "2027-01-01"; time: "03:00:00"         |
| int, float, bool, str | themselves                |
"""

import base64
import hashlib
import json
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    Time,
    Uuid,
)
from sqlalchemy.types import TypeDecorator, TypeEngine

from ..db import UtcDateTime


class UnsupportedType(TypeError):
    pass


def column_kind(column_type: TypeEngine[Any]) -> str:
    if isinstance(column_type, UtcDateTime):
        return "datetime"
    if isinstance(column_type, TypeDecorator):
        raise UnsupportedType(f"{type(column_type).__name__}: teach backup/codec.py about it")
    if isinstance(column_type, Uuid):
        return "uuid"
    if isinstance(column_type, JSON):
        return "json"
    if isinstance(column_type, Boolean):
        return "bool"
    if isinstance(column_type, Integer):
        return "int"
    if isinstance(column_type, Float):
        return "float"
    if isinstance(column_type, Numeric):
        return "decimal"
    if isinstance(column_type, String):
        return "str"
    if isinstance(column_type, LargeBinary):
        return "bytes"
    if isinstance(column_type, DateTime):
        raise UnsupportedType("naive DateTime: use echobook_server.db.UtcDateTime")
    if isinstance(column_type, Date):
        return "date"
    if isinstance(column_type, Time):
        return "time"
    raise UnsupportedType(f"{type(column_type).__name__}: teach backup/codec.py about it")


def _sa_type(kind: str) -> TypeEngine[Any]:
    types: dict[str, TypeEngine[Any]] = {
        "uuid": Uuid(),
        "datetime": UtcDateTime(),
        "json": JSON(),
        "bytes": LargeBinary(),
        "int": BigInteger(),
        "float": Float(),
        "decimal": Numeric(),
        "bool": Boolean(),
        "str": Text(),
        "date": Date(),
        "time": Time(),
    }
    try:
        return types[kind]
    except KeyError:
        raise UnsupportedType(f"unknown column kind {kind!r} in the backup") from None


def columns_of(table: Table) -> list[dict[str, str]]:
    return [{"name": c.name, "kind": column_kind(c.type)} for c in table.columns]


def loading_table(name: str, columns: list[dict[str, str]]) -> Table:
    """A table to insert rows into, typed from the backup's own description of its columns (not
    today's models, so a backup taken at an older revision loads into that revision's schema).
    Values bind exactly as the application's own types would bind them on each database."""
    return Table(name, MetaData(), *(Column(c["name"], _sa_type(c["kind"])) for c in columns))


def encode(kind: str, value: Any) -> Any:
    if value is None:
        return None
    if kind == "uuid":
        return str(value)
    if kind == "datetime":
        assert isinstance(value, datetime)
        return value.astimezone(UTC).isoformat()
    if kind == "bytes":
        return base64.b64encode(bytes(value)).decode("ascii")
    if kind == "decimal":
        return str(value)
    if kind in ("date", "time"):
        return value.isoformat()
    return value


def decode(kind: str, value: Any) -> Any:
    if value is None:
        return None
    if kind == "uuid":
        return uuid.UUID(value)
    if kind == "datetime":
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    if kind == "bytes":
        return base64.b64decode(value, validate=True)
    if kind == "decimal":
        return Decimal(value)
    if kind == "date":
        return date.fromisoformat(value)
    if kind == "time":
        return time.fromisoformat(value)
    return value


def encode_row(columns: list[dict[str, str]], row: Any) -> dict[str, Any]:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    return {c["name"]: encode(c["kind"], mapping[c["name"]]) for c in columns}


def decode_row(columns: list[dict[str, str]], data: dict[str, Any]) -> dict[str, Any]:
    return {c["name"]: decode(c["kind"], data.get(c["name"])) for c in columns}


def dump_line(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


class ContentDigest:
    """A digest of a table's rows that doesn't depend on their order (databases sort text keys
    by different collations): the sum of each row's sha256, modulo 2**256. Primary keys make
    every row distinct, so no two rows can cancel out."""

    def __init__(self) -> None:
        self.total = 0
        self.rows = 0

    def add(self, line: bytes) -> None:
        self.total = (self.total + int.from_bytes(hashlib.sha256(line).digest())) % (1 << 256)
        self.rows += 1

    def hexdigest(self) -> str:
        return self.total.to_bytes(32).hex()
