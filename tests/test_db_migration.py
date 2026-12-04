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


def test_v5_to_v6_adds_quota_tables(tmp_path: Path):
    path = tmp_path / "v5.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY)")
    connection.execute("PRAGMA user_version=5")
    connection.commit()
    connection.close()

    db = Database(path)
    db.open()
    assert db.scalar("PRAGMA user_version") == 6
    tables = {row[0] for row in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"quota_snapshots", "quota_collector_state"} <= tables
    db.close()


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
    assert not check.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='quota_snapshots'").fetchone()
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
    assert check.execute("PRAGMA user_version").fetchone()[0] == 6
    columns = {row[1] for row in check.execute("PRAGMA table_info(agent_tasks)")}
    assert {"base_ref", "base_sha"} <= columns
    assert check.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='quota_snapshots'").fetchone()
    check.close()
