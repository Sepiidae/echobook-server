"""`echobook backup create|restore|list|verify` and `echobook db migrate --to`."""

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from ..config import Settings
from ..db import make_engine, make_sessionmaker
from ..security.crypto import SecretBox, load_master_key
from .archive import BackupError, BackupReader, backup_name, write_backup
from .sections import parse_sections, with_dependencies


def _say(message: str) -> None:
    print(message, flush=True)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _box(settings: Settings) -> SecretBox:
    secret = settings.secret_key.get_secret_value() if settings.secret_key else None
    return SecretBox(load_master_key(secret, settings.data_dir))


def _prepare(settings: Settings, url: str) -> None:
    if url.startswith("sqlite"):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        database = make_url(url).database
        if database and database != ":memory:":
            Path(database).parent.mkdir(parents=True, exist_ok=True)


async def run(settings: Settings, args: argparse.Namespace) -> int:
    try:
        if args.backup_command == "create":
            return await _create(settings, args.sections, args.out)
        if args.backup_command == "restore":
            return await _restore(
                settings, Path(args.file), args.force, args.database, args.old_secret_key_file
            )
        if args.backup_command == "list":
            return await _list(settings)
        return _verify(Path(args.file))
    except (BackupError, ValueError) as exc:
        return _fail(str(exc))


async def _create(settings: Settings, sections: str | None, out: str | None) -> int:
    chosen = parse_sections(sections.split(",") if sections else None)
    added = with_dependencies(chosen) - chosen
    if added:
        _say(f"also backing up what those depend on: {', '.join(sorted(added))}")
    name = backup_name()
    if out is None:
        path = settings.data_dir / "backups" / name
    elif out.endswith(".zip"):
        path = Path(out)
    else:
        path = Path(out) / name
    url = settings.resolved_database_url()
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        manifest = await write_backup(engine, path, chosen, _box(settings))
    finally:
        await engine.dispose()
    rows = sum(t["rows"] for t in manifest["tables"])
    _say(f"backup written to {path}: {rows} rows, sections {', '.join(manifest['sections'])}")
    _say("it holds password hashes and sealed secrets: keep it as safe as the database")
    return 0


async def _restore(
    settings: Settings, path: Path, force: bool, database: str | None, old_key_file: str | None
) -> int:
    from .restore import restore

    old_box = None
    if old_key_file:
        old_box = SecretBox(Path(old_key_file).read_text().strip().encode())
    url = database or settings.resolved_database_url()
    _prepare(settings, url)
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        result = await restore(
            engine,
            url,
            path,
            _box(settings),
            backup_dir=settings.data_dir / "backups",
            force=force,
            old_box=old_box,
            say=_say,
        )
    finally:
        await engine.dispose()
    _say(
        f"restored {result.rows} rows in {result.tables} tables "
        f"(schema {result.from_revision} -> {result.to_revision})"
    )
    if result.resealed:
        _say(f"re-sealed {result.resealed} secrets under this server's key")
    return 0


async def _list(settings: Settings) -> int:
    from . import service

    url = settings.resolved_database_url()
    box = _box(settings)
    engine = make_engine(url, settings.sqlite_journal_mode)
    try:
        async with make_sessionmaker(engine)() as session:
            try:
                schedule = await service.get_schedule(session)
            except Exception:  # no schema yet: the default destination
                await session.rollback()
                schedule = service.DEFAULT_SCHEDULE
            target = await service.destination(session, settings, box, schedule["destination"])
            files = await target.list()
    finally:
        await engine.dispose()
    _say(f"backups in {target.label}:")
    for f in files:
        when = f.created_at.isoformat() if f.created_at else "?"
        _say(f"  {f.name}  {f.size} bytes  {when}{'  (scheduled)' if f.scheduled else ''}")
    if not files:
        _say("  none")
    return 0


def _verify(path: Path) -> int:
    with BackupReader(path) as reader:
        reader.verify()
        manifest = reader.manifest
    rows = sum(t["rows"] for t in manifest["tables"])
    _say(
        f"{path.name}: OK. {rows} rows, revision {manifest['alembic_revision']}, "
        f"server {manifest['server_version']}, sections {', '.join(manifest['sections'])}"
    )
    return 0


async def db_migrate(settings: Settings, to: str) -> int:
    from .dbcopy import copy_database, safe_url

    source_url = settings.resolved_database_url()
    if make_url(source_url) == make_url(to):
        return _fail("the target is the database this server uses")
    _prepare(settings, to)
    source = make_engine(source_url, settings.sqlite_journal_mode)
    target = make_engine(to, settings.sqlite_journal_mode)
    try:
        checks = await copy_database(source, target, say=_say)
    except BackupError as exc:
        return _fail(str(exc))
    finally:
        await source.dispose()
        await target.dispose()
    rows = sum(c.rows for c in checks)
    _say(f"copied and verified {rows} rows in {len(checks)} tables")
    _say("nothing has been switched over. To use the new database, stop the server and set")
    _say(f"  ECHOBOOK_DATABASE_URL={safe_url(to)}")
    _say("(with its real password), keep the same ECHOBOOK_SECRET_KEY or secret.key, and start it.")
    return 0
