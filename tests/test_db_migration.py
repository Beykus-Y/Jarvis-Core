from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from jarvis_core.db import Database


def make_v4_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY)")
    connection.execute("PRAGMA user_version=4")
    connection.commit()
    connection.close()


def test_v4_to_v5_migration_rolls_back_atomically(tmp_path: Path):
    path = tmp_path / "v4.sqlite"
    make_v4_database(path)

    class FailSecondAlter:
        def __init__(self, connection):
            self.connection = connection
            self.alters = 0

        def execute(self, statement):
            if statement.startswith("ALTER TABLE agent_tasks"):
                self.alters += 1
                if self.alters == 2:
                    raise sqlite3.OperationalError("injected migration failure")
            return self.connection.execute(statement)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    db = Database(path)
    db._connection = FailSecondAlter(sqlite3.connect(path, isolation_level=None))
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        db._migrate()
    db.close()

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 4
    columns = {row[1] for row in check.execute("PRAGMA table_info(agent_tasks)")}
    assert "base_ref" not in columns
    assert "base_sha" not in columns
    check.close()


def test_concurrent_v4_to_v5_migration_is_serialized(tmp_path: Path):
    path = tmp_path / "v4.sqlite"
    make_v4_database(path)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def migrate() -> None:
        db = Database(path)
        db._connection = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            barrier.wait(timeout=5)
            db._migrate()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            db.close()

    threads = [threading.Thread(target=migrate) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 5
    columns = {row[1] for row in check.execute("PRAGMA table_info(agent_tasks)")}
    assert {"base_ref", "base_sha"} <= columns
    check.close()


@pytest.mark.parametrize("journal_mode", ["WAL", "DELETE"])
def test_read_only_open_preserves_restored_journal_mode(tmp_path: Path, journal_mode: str):
    path = tmp_path / f"restored-{journal_mode.lower()}.sqlite"
    connection = sqlite3.connect(path)
    actual = connection.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0].upper()
    connection.execute("CREATE TABLE restored(value INTEGER)")
    connection.execute("INSERT INTO restored VALUES(42)")
    connection.commit()
    connection.close()
    assert actual == journal_mode

    db = Database(path)
    db.open(read_only=True)
    assert db.connection.execute("PRAGMA journal_mode").fetchone()[0].upper() == journal_mode
    assert db.scalar("SELECT value FROM restored") == 42
    with pytest.raises(sqlite3.OperationalError):
        db.execute("INSERT INTO restored VALUES(43)")
    db.close()

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA journal_mode").fetchone()[0].upper() == journal_mode
    assert check.execute("SELECT COUNT(*) FROM restored").fetchone()[0] == 1
    check.close()
