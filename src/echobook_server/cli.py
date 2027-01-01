"""`echobook` command line."""

import argparse
import asyncio
import json
import sys

from . import __version__
from .config import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="echobook", description="EchoBook server")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the API server")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    sub.add_parser("openapi", help="print the OpenAPI document")
    mig = sub.add_parser("migrate", help="bring the database schema up to date")
    mig.add_argument("--revision", default="head", help="target revision (default: head)")
    backup = sub.add_parser("backup", help="snapshot the database (SQLite only until M4)")
    backup.add_argument("--reason", default="manual", help="label for the snapshot file name")
    args = parser.parse_args(argv)
    settings = Settings()

    if args.command == "openapi":
        from .app import create_app

        json.dump(create_app().openapi(), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0

    if args.command == "migrate":
        return asyncio.run(_migrate(settings, args.revision))

    if args.command == "backup":
        from .backup.snapshot import snapshot_sqlite

        url = settings.resolved_database_url()
        path = snapshot_sqlite(url, settings.data_dir / "backups", args.reason)
        if path is None:
            print("nothing to snapshot: no SQLite database here (use your database's own backups)")
        else:
            print(f"snapshot written to {path}")
        return 0

    import uvicorn

    from .app import create_app

    uvicorn.run(
        create_app(settings),
        host=args.host or settings.host,
        port=args.port or settings.port,
    )
    return 0


async def _migrate(settings: Settings, revision: str) -> int:
    from . import migrate
    from .db import make_engine

    url = settings.resolved_database_url()
    if url.startswith("sqlite"):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(url)
    try:
        before = await migrate.current_revision(engine)
        await migrate.upgrade(engine, revision)
        after = await migrate.current_revision(engine)
    finally:
        await engine.dispose()
    print(f"schema: {before or 'empty'} -> {after}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
