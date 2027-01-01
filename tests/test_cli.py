import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from echobook_server import migrate
from echobook_server.backup.snapshot import KEEP, snapshot_sqlite
from echobook_server.cli import main


def test_migrate_then_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ECHOBOOK_DATABASE_URL", raising=False)
    assert main(["migrate"]) == 0
    assert f"empty -> {migrate.head_revision()}" in capsys.readouterr().out

    assert main(["backup", "--reason", "pre-upgrade"]) == 0
    (snap,) = (tmp_path / "backups").glob("pre-upgrade-*.sqlite3")
    with sqlite3.connect(snap) as db:
        (version,) = db.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version == migrate.head_revision()


def test_backup_without_sqlite_is_a_noop(tmp_path: Path) -> None:
    assert snapshot_sqlite(f"sqlite+aiosqlite:///{tmp_path}/none.db", tmp_path / "b", "x") is None
    assert snapshot_sqlite("postgresql+asyncpg://u@h/db", tmp_path / "b", "x") is None


def test_backup_keeps_the_newest(tmp_path: Path) -> None:
    db = tmp_path / "echobook.db"
    sqlite3.connect(db).close()
    url = f"sqlite+aiosqlite:///{db}"
    for _ in range(KEEP + 3):
        snapshot_sqlite(url, tmp_path / "b", "manual")
    assert len(list((tmp_path / "b").glob("manual-*.sqlite3"))) == KEEP


def test_worker_runs_until_told_to_stop(tmp_path: Path) -> None:
    env = {**os.environ, "ECHOBOOK_DATA_DIR": str(tmp_path), "ECHOBOOK_DATABASE_URL": ""}
    command = [sys.executable, "-m", "echobook_server.cli", "worker", "--slots", "1"]
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as worker:
        assert worker.stdout is not None
        line = worker.stdout.readline()
        assert "1 slots" in line, line
        worker.send_signal(signal.SIGTERM if sys.platform != "win32" else signal.CTRL_C_EVENT)
        assert worker.wait(30) == 0


def test_worker_needs_a_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(tmp_path))
    assert main(["worker", "--slots", "0"]) == 2
