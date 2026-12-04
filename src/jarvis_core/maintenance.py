"""Cross-process maintenance admission fence stored outside the application DB.

The SQLite sidecar is deliberately separate from the restorable application
database. A transaction around admission spans the task enqueue, so drain and
new task creation have a single serialization point across processes.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .timeutil import isoformat, utcnow

MODES = {"normal", "draining", "health_only", "error"}


class MaintenanceError(RuntimeError):
    """Maintenance state is missing, corrupt, or unavailable."""


class MaintenanceFenced(RuntimeError):
    """A write admission was rejected by the maintenance fence."""


class MaintenanceGate:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            marker = self.path.with_suffix(self.path.suffix + ".initialized")
            path_exists = self.path.exists()
            if not path_exists and marker.exists():
                raise MaintenanceError("maintenance state missing after initialization")
            if path_exists and self.path.stat().st_size > 0 and not marker.exists():
                # Only the first creator may initialize an unmarked database.
                # Existing sidecar state without its durable marker is ambiguous.
                probe = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
                try:
                    table = probe.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_state'"
                    ).fetchone()
                finally:
                    probe.close()
                if table is None:
                    raise MaintenanceError("maintenance state invalid")
            conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None, check_same_thread=False)
            os.chmod(self.path, 0o600)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_state'"
            ).fetchone()
            if table is None:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS maintenance_state ("
                    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                    "mode TEXT NOT NULL, generation INTEGER NOT NULL, updated_at TEXT NOT NULL)"
                )
                conn.execute("INSERT OR IGNORE INTO maintenance_state VALUES(1,'normal',0,?)", (isoformat(utcnow()),))
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS maintenance_workers ("
                    "token TEXT PRIMARY KEY, task_id TEXT NOT NULL, started_at TEXT NOT NULL)"
                )
                conn.execute("COMMIT")
            workers = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_workers'"
            ).fetchone()
            if workers is None:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS maintenance_workers ("
                    "token TEXT PRIMARY KEY, task_id TEXT NOT NULL, started_at TEXT NOT NULL)"
                )
            try:
                descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                    handle.write("1\n")
            return conn
        except (OSError, sqlite3.Error) as exc:
            raise MaintenanceError("maintenance state unavailable") from exc

    @staticmethod
    def _row(conn: sqlite3.Connection) -> dict:
        try:
            row = conn.execute("SELECT mode,generation,updated_at FROM maintenance_state WHERE singleton=1").fetchone()
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance state unreadable") from exc
        if row is None or row["mode"] not in MODES or not isinstance(row["generation"], int):
            raise MaintenanceError("maintenance state invalid")
        return dict(row)

    def status(self) -> dict:
        conn = self._connect()
        try:
            return self._row(conn)
        finally:
            conn.close()

    @contextmanager
    def admission(self) -> Iterator[None]:
        """Serialize the gate check with a caller's task-row insertion."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] != "normal":
                raise MaintenanceFenced(f"maintenance mode is {state['mode']}")
            yield
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def begin_drain(self) -> dict:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] == "normal":
                conn.execute(
                    "UPDATE maintenance_state SET mode='draining',generation=generation+1,updated_at=? WHERE singleton=1",
                    (isoformat(utcnow()),),
                )
            elif state["mode"] not in {"draining", "health_only"}:
                raise MaintenanceFenced("maintenance state is fail-closed")
            conn.execute("COMMIT")
            return self.status()
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def enter_health_only_if_idle(self, generation: int, active_count) -> tuple[dict, int | None]:
        """Fence finalizers and admissions at one serialization point before health-only."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] == "health_only" and state["generation"] == generation:
                active = active_count()
                conn.execute("COMMIT")
                return self.status(), active
            if state["mode"] != "draining" or state["generation"] != generation:
                raise MaintenanceFenced("maintenance generation or mode mismatch")
            total = active_count()
            if total:
                conn.execute("COMMIT")
                return self.status(), total
            conn.execute(
                "UPDATE maintenance_state SET mode='health_only',updated_at=? WHERE singleton=1",
                (isoformat(utcnow()),),
            )
            conn.execute("COMMIT")
            return self.status(), 0
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def worker_activity_count(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM maintenance_workers").fetchone()[0])
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity state unreadable") from exc
        finally:
            conn.close()

    def worker_activity_task_ids(self) -> set[str]:
        conn = self._connect()
        try:
            return {str(row[0]) for row in conn.execute("SELECT task_id FROM maintenance_workers")}
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity state unreadable") from exc
        finally:
            conn.close()

    def start_worker_activity(self, task_id: str) -> str:
        token = uuid.uuid4().hex
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] not in {"normal", "draining"}:
                raise MaintenanceFenced("maintenance fence prevents worker activity")
            conn.execute(
                "INSERT INTO maintenance_workers(token,task_id,started_at) VALUES(?,?,?)",
                (token, task_id, isoformat(utcnow())),
            )
            conn.execute("COMMIT")
            return token
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def finish_worker_activity(self, token: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM maintenance_workers WHERE token=?", (token,))
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity update failed") from exc
        finally:
            conn.close()

    def clear_worker_activity(self) -> None:
        """Clear leases only after the singleton supervisor process lock is owned."""
        conn = self._connect()
        try:
            conn.execute("DELETE FROM maintenance_workers")
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity recovery failed") from exc
        finally:
            conn.close()

    @contextmanager
    def resume_guard(self, generation: int) -> Iterator[object]:
        """Keep admissions fenced until runtime startup succeeds, then open atomically."""
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise MaintenanceFenced("invalid maintenance generation")
        conn = self._connect()
        completed = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] != "health_only" or state["generation"] != generation:
                raise MaintenanceFenced("maintenance generation or mode mismatch")

            def complete() -> dict:
                nonlocal completed
                if completed:
                    raise MaintenanceFenced("resume transition already completed")
                conn.execute(
                    "UPDATE maintenance_state SET mode='normal',generation=generation+1,updated_at=? WHERE singleton=1",
                    (isoformat(utcnow()),),
                )
                state_after = self._row(conn)
                conn.execute("COMMIT")
                completed = True
                return state_after

            yield complete
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    def fail_closed(self) -> dict:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._row(conn)
            conn.execute(
                "UPDATE maintenance_state SET mode='error',generation=generation+1,updated_at=? WHERE singleton=1",
                (isoformat(utcnow()),),
            )
            conn.execute("COMMIT")
            return self.status()
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
