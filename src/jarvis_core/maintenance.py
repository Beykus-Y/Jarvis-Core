"""Cross-process maintenance admission fence stored outside the application DB.

The SQLite sidecar is deliberately separate from the restorable application
database. A transaction around admission spans the task enqueue, so drain and
new task creation have a single serialization point across processes.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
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

    @property
    def _marker(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".initialized")

    def initialize(self, *, initial_mode: str = "normal", initial_generation: int = 0) -> dict:
        """Explicitly create the initial fence during process startup or bootstrap."""
        if initial_mode not in {"normal", "health_only"}:
            raise MaintenanceError(f"unsupported initial maintenance mode: {initial_mode}")
        if type(initial_generation) is not int or initial_generation < 0:
            raise MaintenanceError("initial maintenance generation must be a non-negative integer")
        try:
            if self.path.exists() and self._marker.exists():
                return self.status()
            if self.path.exists() or self._marker.exists():
                raise MaintenanceError("maintenance state is incomplete")
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = self.path.with_suffix(self.path.suffix + ".init-lock")
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                path_exists = self.path.exists()
                marker_exists = self._marker.exists()
                if path_exists or marker_exists:
                    if path_exists and marker_exists:
                        return self.status()
                    raise MaintenanceError("maintenance state is incomplete")
                conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
                try:
                    conn.execute("PRAGMA busy_timeout=30000")
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "CREATE TABLE maintenance_state ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "mode TEXT NOT NULL, generation INTEGER NOT NULL, updated_at TEXT NOT NULL)"
                    )
                    conn.execute(
                        "CREATE TABLE maintenance_workers ("
                        "token TEXT PRIMARY KEY, task_id TEXT NOT NULL, started_at TEXT NOT NULL, "
                        "owner_pid INTEGER NOT NULL)"
                    )
                    conn.execute(
                        "INSERT INTO maintenance_state VALUES(1,?,?,?)",
                        (initial_mode, initial_generation, isoformat(utcnow())),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
                os.chmod(self.path, 0o600)
                descriptor = os.open(self._marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                    handle.write("1\n")
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            return self.status()
        except MaintenanceError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise MaintenanceError("maintenance state unavailable") from exc

    def _connect(self) -> sqlite3.Connection:
        conn = None
        try:
            if not self.path.exists() or not self._marker.exists():
                raise MaintenanceError("maintenance state unavailable")
            conn = sqlite3.connect(
                self.path.as_uri() + "?mode=rw", uri=True, timeout=30.0, isolation_level=None, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            self._row(conn)
            return conn
        except MaintenanceError:
            if conn is not None:
                conn.close()
            raise
        except (OSError, sqlite3.Error) as exc:
            if conn is not None:
                conn.close()
            raise MaintenanceError("maintenance state unavailable") from exc

    @staticmethod
    def _row(conn: sqlite3.Connection) -> dict:
        try:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('maintenance_state','maintenance_workers')"
                )
            }
            if tables != {"maintenance_state", "maintenance_workers"}:
                raise MaintenanceError("maintenance schema incomplete")
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(maintenance_workers)")}
            if not {"token", "task_id", "started_at", "owner_pid"}.issubset(columns):
                raise MaintenanceError("maintenance schema incomplete")
            row = conn.execute("SELECT mode,generation,updated_at FROM maintenance_state WHERE singleton=1").fetchone()
        except MaintenanceError:
            raise
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance state unreadable") from exc
        if row is None or row["mode"] not in MODES or not isinstance(row["generation"], int):
            raise MaintenanceError("maintenance state invalid")
        return dict(row)

    def status(self) -> dict:
        """Read existing state without creating files, directories, or schema."""
        if not self.path.exists() or not self._marker.exists():
            raise MaintenanceError("maintenance state unavailable")
        conn = None
        try:
            conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
        except (OSError, sqlite3.Error) as exc:
            if conn is not None:
                conn.close()
            raise MaintenanceError("maintenance state unavailable") from exc
        try:
            return self._row(conn)
        except MaintenanceError:
            raise
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance state unreadable") from exc
        finally:
            conn.close()

    @contextmanager
    def admission(self) -> Iterator[None]:
        """Serialize the gate check with a caller's task-row insertion."""
        conn = self._begin_admission()
        try:
            yield
        except Exception:
            self._end_admission(conn, commit=False)
            raise
        else:
            self._end_admission(conn, commit=True)

    @asynccontextmanager
    async def async_admission(self):
        """Async variant so SQLite lock waits never block the MCP event loop."""
        acquire = asyncio.create_task(asyncio.to_thread(self._begin_admission))
        try:
            conn = await asyncio.shield(acquire)
        except asyncio.CancelledError:
            try:
                conn = await asyncio.shield(acquire)
            except BaseException:
                raise
            await self._end_admission_async(conn, commit=False)
            raise
        try:
            yield
        except BaseException:
            await self._end_admission_async(conn, commit=False)
            raise
        else:
            await self._end_admission_async(conn, commit=True)

    @staticmethod
    async def _end_admission_async(conn: sqlite3.Connection, *, commit: bool) -> None:
        finish = asyncio.create_task(asyncio.to_thread(MaintenanceGate._end_admission, conn, commit=commit))
        try:
            await asyncio.shield(finish)
        except asyncio.CancelledError:
            await asyncio.shield(finish)
            raise

    def _begin_admission(self) -> sqlite3.Connection:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            if state["mode"] != "normal":
                raise MaintenanceFenced(f"maintenance mode is {state['mode']}")
            return conn
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            raise

    @staticmethod
    def _end_admission(conn: sqlite3.Connection, *, commit: bool) -> None:
        try:
            if conn.in_transaction:
                conn.execute("COMMIT" if commit else "ROLLBACK")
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

    def worker_effect_count(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM maintenance_workers WHERE task_id LIKE '@%'").fetchone()[0])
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

    def start_worker_activity(self, task_id: str, *, allow_draining: bool = True) -> str:
        token = uuid.uuid4().hex
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._row(conn)
            allowed = {"normal", "draining"} if allow_draining else {"normal"}
            if state["mode"] not in allowed:
                raise MaintenanceFenced("maintenance fence prevents worker activity")
            conn.execute(
                "INSERT INTO maintenance_workers(token,task_id,started_at,owner_pid) VALUES(?,?,?,?)",
                (token, task_id, isoformat(utcnow()), os.getpid()),
            )
            conn.execute("COMMIT")
            return token
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def start_background_activity(self, name: str, *, allow_draining: bool = False) -> str:
        if not name or not name.replace("_", "").isalnum():
            raise MaintenanceFenced("invalid background activity")
        return self.start_worker_activity("@" + name, allow_draining=allow_draining)

    def finish_worker_activity(self, token: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM maintenance_workers WHERE token=?", (token,))
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity update failed") from exc
        finally:
            conn.close()

    def clear_worker_activity(self) -> None:
        """Clear supervisor leases only after the singleton supervisor lock is owned."""
        conn = self._connect()
        try:
            conn.execute("DELETE FROM maintenance_workers WHERE task_id<>'@event_delivery'")
        except sqlite3.Error as exc:
            raise MaintenanceError("maintenance activity recovery failed") from exc
        finally:
            conn.close()

    def clear_stale_worker_activity(self) -> None:
        """Clear only leases whose owner process is provably absent."""
        conn = self._connect()
        try:
            rows = conn.execute("SELECT token,owner_pid FROM maintenance_workers").fetchall()
            stale = []
            for row in rows:
                pid = row["owner_pid"]
                if not isinstance(pid, int) or pid <= 0:
                    continue
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    stale.append((row["token"],))
                except PermissionError:
                    continue
                except OSError as exc:
                    if exc.errno == errno.ESRCH:
                        stale.append((row["token"],))
            if stale:
                conn.executemany("DELETE FROM maintenance_workers WHERE token=?", stale)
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
