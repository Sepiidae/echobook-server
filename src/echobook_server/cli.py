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
    worker = sub.add_parser("worker", help="run job queue workers only (no API)")
    worker.add_argument("--slots", type=int, help="jobs to run at once (default: ECHOBOOK_WORKERS)")
    mig = sub.add_parser("migrate", help="bring the database schema up to date")
    mig.add_argument("--revision", default="head", help="target revision (default: head)")
    backup = sub.add_parser(
        "backup",
        help="portable backups: create, restore, list, verify",
        description="Without a subcommand: a quick SQLite file snapshot (the pre-upgrade one).",
    )
    backup.add_argument("--reason", default="manual", help="label for the snapshot file name")
    backup_sub = backup.add_subparsers(dest="backup_command")
    create_backup = backup_sub.add_parser("create", help="write a portable backup")
    create_backup.add_argument(
        "--sections",
        help="comma-separated: users, orgs, storage, library, jobs, settings "
        "(default: all but jobs; sections these depend on are added)",
    )
    create_backup.add_argument(
        "--out", help="a .zip file or a directory (default: <data dir>/backups)"
    )
    restore_backup = backup_sub.add_parser("restore", help="restore a portable backup")
    restore_backup.add_argument("file")
    restore_backup.add_argument(
        "--force", action="store_true", help="snapshot and wipe a database that isn't empty"
    )
    restore_backup.add_argument("--database", help="restore into this database URL instead")
    restore_backup.add_argument(
        "--old-secret-key-file",
        help="file holding the secret key the backup was made with, to re-seal its secrets "
        "under this server's key",
    )
    backup_sub.add_parser("list", help="list backups in the scheduled backups' destination")
    verify_backup = backup_sub.add_parser("verify", help="check a backup's checksums")
    verify_backup.add_argument("file")
    db = sub.add_parser("db", help="database tools")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_migrate = db_sub.add_parser(
        "migrate", help="copy everything into another database (SQLite, PostgreSQL, MariaDB)"
    )
    db_migrate.add_argument("--to", required=True, help="the target database URL")
    admin = sub.add_parser("admin", help="manage administrators")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    create = admin_sub.add_parser("create", help="create an administrator account")
    create.add_argument("--username", required=True)
    create.add_argument("--email")
    create.add_argument(
        "--password-stdin", action="store_true", help="read the password from standard input"
    )
    args = parser.parse_args(argv)
    settings = Settings()

    if args.command == "openapi":
        from .app import create_app

        json.dump(create_app().openapi(), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0

    if args.command == "migrate":
        return asyncio.run(_migrate(settings, args.revision))

    if args.command == "worker":
        return asyncio.run(_worker(settings, args.slots))

    if args.command == "backup" and args.backup_command is not None:
        from .backup import cli as backup_cli

        return asyncio.run(backup_cli.run(settings, args))

    if args.command == "db":
        from .backup import cli as backup_cli

        return asyncio.run(backup_cli.db_migrate(settings, args.to))

    if args.command == "backup":
        from .backup.snapshot import snapshot_sqlite

        url = settings.resolved_database_url()
        path = snapshot_sqlite(url, settings.data_dir / "backups", args.reason)
        if path is None:
            print("nothing to snapshot: no SQLite database here (use your database's own backups)")
        else:
            print(f"snapshot written to {path}")
        return 0

    if args.command == "admin":
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\n")
        else:
            import getpass

            password = getpass.getpass("Password: ")
            if getpass.getpass("Again: ") != password:
                print("the passwords don't match", file=sys.stderr)
                return 1
        return asyncio.run(_create_admin(settings, args.username, args.email, password))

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
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        before = await migrate.current_revision(engine)
        await migrate.upgrade(engine, revision)
        after = await migrate.current_revision(engine)
    finally:
        await engine.dispose()
    print(f"schema: {before or 'empty'} -> {after}")
    return 0


async def _worker(settings: Settings, slots: int | None) -> int:
    import contextlib
    import signal

    from . import migrate
    from .catalogs import CatalogHttp, MemoryCache
    from .db import make_engine, make_sessionmaker
    from .imports import sync as _import_jobs  # noqa: F401 - registers the import job kind
    from .ingest import catalog as _catalog_jobs  # noqa: F401 - registers the catalog job kinds
    from .ingest import jobs as _ingest_jobs  # noqa: F401 - registers the ingest job kinds
    from .jobs import Worker, default_registry
    from .security.crypto import SecretBox, load_master_key
    from .services import catalogs as catalog_service
    from .tts import jobs as tts_jobs  # registers the audiobook job kind

    slots = settings.workers if slots is None else slots
    if slots < 1:
        print("a worker needs at least one slot", file=sys.stderr)
        return 2
    url = settings.resolved_database_url()
    if url.startswith("sqlite"):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        if settings.auto_migrate:
            await migrate.upgrade(engine)
        if await migrate.current_revision(engine) != migrate.head_revision():
            print("the database schema is out of date: run `echobook migrate`", file=sys.stderr)
            return 1
        from .backup import service as backup_service

        secret = settings.secret_key.get_secret_value() if settings.secret_key else None
        master_key = load_master_key(secret, settings.data_dir)
        box = SecretBox(master_key)
        maker = make_sessionmaker(engine)
        http = CatalogHttp(
            cache=MemoryCache(), min_interval=settings.catalog_request_interval_seconds
        )
        catalogs = catalog_service.Catalogs(
            http, settings.data_dir, catalog_service.cover_key(master_key)
        )
        scheduler = backup_service.Scheduler(maker, settings.backup_schedule_poll_seconds)
        worker = Worker(
            maker,
            default_registry,
            slots=slots,
            lease_seconds=settings.job_lease_seconds,
            poll_seconds=settings.job_poll_seconds,
            limits=settings.job_limits,
            resources={"settings": settings, "box": box, "catalogs": catalogs},
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows has no signal handlers in asyncio: Ctrl+C raises KeyboardInterrupt instead.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        kinds = ", ".join(default_registry.names()) or "none yet"
        print(f"worker {worker.id}: {slots} slots; job kinds: {kinds}", flush=True)
        worker.start()
        scheduler.start()
        sweeper = asyncio.create_task(
            tts_jobs.sweep_loop(maker, settings, settings.tts_sweep_seconds)
        )
        try:
            await stop.wait()
        finally:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
            await scheduler.stop()
            await worker.stop()  # running jobs go back to the queue for another worker
            await http.aclose()
    finally:
        await engine.dispose()
    return 0


async def _create_admin(settings: Settings, username: str, email: str | None, password: str) -> int:
    from sqlalchemy.exc import IntegrityError

    from . import migrate
    from .db import make_engine, make_sessionmaker
    from .models import ServerSetting
    from .services import auth

    url = settings.resolved_database_url()
    if url.startswith("sqlite"):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        await migrate.upgrade(engine)
        async with make_sessionmaker(engine)() as session:
            try:
                user = await auth.create_user(
                    session, username, password, email=email, is_admin=True
                )
                if await session.get(ServerSetting, auth.SETUP_SETTING) is None:
                    session.add(ServerSetting(key=auth.SETUP_SETTING, value={"done": True}))
                await session.commit()
            except auth.AuthError as exc:
                print(f"not created: {exc}", file=sys.stderr)
                return 1
            except IntegrityError:  # /setup or another command got there at the same moment
                print("not created: that username or email was taken meanwhile", file=sys.stderr)
                return 1
            print(f"administrator {user.username} created")
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
