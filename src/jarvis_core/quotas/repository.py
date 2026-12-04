"""SQLite persistence for normalized quota snapshots and collector health."""

from __future__ import annotations

from typing import Any

from ..db import Database
from ..timeutil import isoformat, utcnow
from .contract import QuotaSnapshot, QuotaWindow

_COLUMNS = (
    "snapshot_id",
    "provider",
    "subscription",
    "scope",
    "bucket_id",
    "window_id",
    "window_kind",
    "window_minutes",
    "used_percent",
    "remaining_percent",
    "raw_percent",
    "raw_percent_semantics",
    "remaining_absolute",
    "unit",
    "limited",
    "resets_at",
    "measured_at",
    "source",
    "status",
    "correlation_id",
    "phase",
    "created_at",
)
_SELECT = "SELECT " + ", ".join(_COLUMNS) + " FROM quota_snapshots"
_INSERT = (
    "INSERT OR REPLACE INTO quota_snapshots("
    + ", ".join(_COLUMNS)
    + ") VALUES("
    + ",".join("?" for _ in _COLUMNS)
    + ")"
)


class QuotaRepository:
    def __init__(self, db: Database, *, history_limit: int = 200) -> None:
        self.db = db
        self.history_limit = max(1, history_limit)

    def insert_snapshot(self, snapshot: QuotaSnapshot) -> None:
        """Insert one normalized snapshot and prune bounded per-bucket history."""

        created_at = isoformat(utcnow())
        rows = [
            (
                snapshot.snapshot_id,
                snapshot.provider,
                snapshot.subscription,
                snapshot.scope,
                window.bucket_id,
                window.window_id,
                window.window_kind,
                window.window_minutes,
                window.used_percent,
                window.remaining_percent,
                window.raw_percent,
                window.raw_percent_semantics,
                window.remaining_absolute,
                window.unit,
                None if window.limited is None else int(window.limited),
                window.resets_at,
                snapshot.measured_at,
                snapshot.source,
                window.status,
                snapshot.correlation_id,
                snapshot.phase,
                created_at,
            )
            for window in snapshot.windows
        ]
        if not rows:
            return
        with self.db.transaction() as conn:
            conn.executemany(_INSERT, rows)
            for bucket_id in {window.bucket_id for window in snapshot.windows}:
                self._prune_bucket(conn, snapshot, bucket_id)

    def _prune_bucket(self, conn, snapshot: QuotaSnapshot, bucket_id: str) -> None:
        conn.execute(
            "DELETE FROM quota_snapshots WHERE provider=? AND scope=? AND bucket_id=? "
            "AND (? IS NULL OR subscription=?) AND snapshot_id NOT IN ("
            "  SELECT snapshot_id FROM quota_snapshots WHERE provider=? AND scope=? AND bucket_id=? "
            "  AND (? IS NULL OR subscription=?) "
            "  ORDER BY measured_at DESC, created_at DESC, snapshot_id DESC LIMIT ?"
            ")",
            (
                snapshot.provider,
                snapshot.scope,
                bucket_id,
                snapshot.subscription,
                snapshot.subscription,
                snapshot.provider,
                snapshot.scope,
                bucket_id,
                snapshot.subscription,
                snapshot.subscription,
                self.history_limit,
            ),
        )

    def latest(self, *, provider: str | None = None, scope: str | None = None) -> list[QuotaSnapshot]:
        clauses = []
        params: list[Any] = []
        if provider is not None:
            clauses.append("provider=?")
            params.append(provider)
        if scope is not None:
            clauses.append("scope=?")
            params.append(scope)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.fetchall(
            "SELECT * FROM ("
            "  SELECT quota_snapshots.*, ROW_NUMBER() OVER ("
            "    PARTITION BY provider, scope, subscription, bucket_id, window_id "
            "    ORDER BY measured_at DESC, created_at DESC, snapshot_id DESC"
            "  ) AS row_number"
            "  FROM quota_snapshots"
            + where
            + ") WHERE row_number=1 ORDER BY provider, subscription, scope, bucket_id, window_id",
            tuple(params),
        )
        return _rows_to_snapshots(rows)

    def history(
        self,
        *,
        provider: str | None = None,
        scope: str | None = None,
        correlation_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> tuple[list[QuotaSnapshot], str | None]:
        clauses = []
        params: list[Any] = []
        if provider is not None:
            clauses.append("provider=?")
            params.append(provider)
        if scope is not None:
            clauses.append("scope=?")
            params.append(scope)
        if correlation_id is not None:
            clauses.append("correlation_id=?")
            params.append(correlation_id)
        if cursor:
            timestamp, _, snapshot_id = cursor.partition("|")
            if timestamp and snapshot_id:
                clauses.append("(measured_at < ? OR (measured_at = ? AND snapshot_id < ?))")
                params.extend([timestamp, timestamp, snapshot_id])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        ids = self.db.fetchall(
            "SELECT snapshot_id, MAX(measured_at) AS measured_at FROM quota_snapshots"
            + where
            + " GROUP BY snapshot_id ORDER BY measured_at DESC, snapshot_id DESC LIMIT ?",
            tuple([*params, limit + 1]),
        )
        page = ids[:limit]
        if not page:
            return [], None
        placeholders = ",".join("?" for _ in page)
        rows = self.db.fetchall(
            _SELECT + f" WHERE snapshot_id IN ({placeholders}) "
            "ORDER BY measured_at DESC, snapshot_id DESC, bucket_id, window_id",
            tuple(row["snapshot_id"] for row in page),
        )
        order = {row["snapshot_id"]: index for index, row in enumerate(page)}
        snapshots = _rows_to_snapshots(rows)
        snapshots.sort(key=lambda item: (order.get(item.snapshot_id, limit), item.snapshot_id))
        next_cursor = None
        if len(ids) > limit:
            last = page[-1]
            next_cursor = f"{last['measured_at']}|{last['snapshot_id']}"
        return snapshots, next_cursor

    def find_before(
        self,
        *,
        correlation_id: str,
        provider: str,
        scope: str,
        before_or_at: str,
    ) -> list[QuotaSnapshot]:
        rows = self.db.fetchall(
            _SELECT + " WHERE correlation_id=? AND phase='before' AND provider=? AND scope=? AND measured_at <= ? "
            " ORDER BY measured_at DESC, created_at DESC LIMIT 500",
            (correlation_id, provider, scope, before_or_at),
        )
        snapshots = _rows_to_snapshots(rows)
        latest: dict[tuple[str | None, str, str], QuotaSnapshot] = {}
        for snapshot in snapshots:
            for window in snapshot.windows:
                key = (snapshot.subscription, window.bucket_id, window.window_id)
                latest.setdefault(key, snapshot)
        return list(latest.values())

    def get_health(self, provider: str, scope: str) -> dict[str, Any] | None:
        row = self.db.fetchone(
            "SELECT provider, scope, status, reason, retry_after_until, updated_at "
            "FROM quota_collector_state WHERE provider=? AND scope=?",
            (provider, scope),
        )
        return dict(row) if row is not None else None

    def set_health(
        self,
        *,
        provider: str,
        scope: str,
        status: str,
        reason: str | None = None,
        retry_after_until: str | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO quota_collector_state(provider, scope, status, reason, retry_after_until, updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(provider, scope) DO UPDATE SET "
            "status=excluded.status, reason=excluded.reason, "
            "retry_after_until=excluded.retry_after_until, updated_at=excluded.updated_at",
            (provider, scope, status, reason, retry_after_until, isoformat(utcnow())),
        )


def _rows_to_snapshots(rows: list[Any]) -> list[QuotaSnapshot]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        snapshot_id = item["snapshot_id"]
        group = grouped.setdefault(
            snapshot_id,
            {
                "provider": item["provider"],
                "subscription": item.get("subscription"),
                "scope": item["scope"],
                "measured_at": item["measured_at"],
                "source": item["source"],
                "status": item["status"],
                "correlation_id": item.get("correlation_id"),
                "phase": item.get("phase"),
                "windows": [],
            },
        )
        group["windows"].append(
            QuotaWindow(
                bucket_id=item["bucket_id"],
                window_id=item["window_id"],
                window_kind=item["window_kind"],
                window_minutes=item.get("window_minutes"),
                used_percent=item.get("used_percent"),
                remaining_percent=item.get("remaining_percent"),
                raw_percent=item.get("raw_percent"),
                raw_percent_semantics=item.get("raw_percent_semantics") or "unknown",
                remaining_absolute=item.get("remaining_absolute"),
                unit=item.get("unit"),
                limited=None if item.get("limited") is None else bool(item["limited"]),
                resets_at=item.get("resets_at"),
                status=item["status"],
            )
        )
    return [QuotaSnapshot(snapshot_id=key, **value) for key, value in grouped.items()]
