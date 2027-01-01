"""Alembic environment. Used by `echobook migrate` and by developers through alembic.ini."""

import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from echobook_server import models  # noqa: F401 - registers every table on Base.metadata
from echobook_server.db import Base, make_engine

config = context.config


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=True,  # SQLite can only ALTER through table copies
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async(url: str) -> None:
    from echobook_server.config import Settings

    engine = make_engine(url, Settings().sqlite_journal_mode)
    async with engine.connect() as connection:
        await connection.run_sync(_configure)
        await connection.commit()
    await engine.dispose()


def _url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    from echobook_server.config import Settings

    return Settings().resolved_database_url()


if context.is_offline_mode():
    context.configure(url=_url(), target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
elif (connection := config.attributes.get("connection")) is not None:
    _configure(connection)
else:
    asyncio.run(_run_async(_url()))
