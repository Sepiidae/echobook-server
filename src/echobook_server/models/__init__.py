"""All tables. Import every model module here so Alembic and backups see the full schema."""

from .server import ServerSetting

__all__ = ["ServerSetting"]
