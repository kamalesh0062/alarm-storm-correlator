"""SQLite access for alarms.db (the alarm queue)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator, Optional

import config
from common.models import Alarm
from common.timeutil import normalize

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alarms (
    alarm_id   TEXT PRIMARY KEY,
    ts         TEXT NOT NULL,
    node_id    TEXT NOT NULL,
    alarm_type TEXT NOT NULL,
    severity   TEXT NOT NULL,
    peer_node  TEXT,
    raw_text   TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'new',
    batch_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_alarms_ts ON alarms(ts);
CREATE INDEX IF NOT EXISTS idx_alarms_state ON alarms(state);
CREATE INDEX IF NOT EXISTS idx_alarms_batch ON alarms(batch_id);
"""

_COLUMNS = "alarm_id, ts, node_id, alarm_type, severity, peer_node, raw_text, state, batch_id"


def _path(path: Optional[Path | str]) -> Path:
    return Path(path) if path is not None else config.ALARMS_DB


@contextmanager
def _connect(path: Optional[Path | str] = None) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(_path(path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(path: Optional[Path | str] = None) -> None:
    with _connect(path):
        pass


def _row_to_alarm(row: sqlite3.Row) -> Alarm:
    return Alarm(**dict(row))


def insert_alarms(alarms: Iterable[Alarm], path: Optional[Path | str] = None) -> int:
    rows = [
        (a.alarm_id, normalize(a.ts), a.node_id, a.alarm_type, a.severity, a.peer_node, a.raw_text, a.state, a.batch_id)
        for a in alarms
    ]
    with _connect(path) as conn:
        cur = conn.executemany(f"INSERT OR IGNORE INTO alarms ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        return cur.rowcount


def get_alarms(
    since: Optional[str] = None,
    until: Optional[str] = None,
    state: Optional[str] = None,
    limit: int = 5000,
    path: Optional[Path | str] = None,
) -> list[Alarm]:
    """Alarms with ``since <= ts <= until`` (both optional, inclusive), oldest first."""
    clauses, params = [], []
    if since:
        clauses.append("ts >= ?")
        params.append(normalize(since))
    if until:
        clauses.append("ts <= ?")
        params.append(normalize(until))
    if state:
        clauses.append("state = ?")
        params.append(state)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    with _connect(path) as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM alarms {where} ORDER BY ts, alarm_id LIMIT ?", params).fetchall()
    return [_row_to_alarm(r) for r in rows]


def get_batch_alarms(batch_id: str, path: Optional[Path | str] = None) -> list[Alarm]:
    with _connect(path) as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM alarms WHERE batch_id = ? ORDER BY ts, alarm_id", (batch_id,)).fetchall()
    return [_row_to_alarm(r) for r in rows]


def get_alarms_by_ids(alarm_ids: Iterable[str], path: Optional[Path | str] = None) -> list[Alarm]:
    ids = list(dict.fromkeys(alarm_ids))
    out: list[Alarm] = []
    with _connect(path) as conn:
        for i in range(0, len(ids), 500):  # SQLite parameter limit
            chunk = ids[i:i + 500]
            rows = conn.execute(f"SELECT {_COLUMNS} FROM alarms WHERE alarm_id IN ({','.join('?' * len(chunk))})",
                                chunk).fetchall()
            out.extend(_row_to_alarm(r) for r in rows)
    return sorted(out, key=lambda a: (a.ts, a.alarm_id))


def mark_queued(alarm_ids: Iterable[str], batch_id: str, path: Optional[Path | str] = None) -> int:
    ids = list(alarm_ids)
    with _connect(path) as conn:
        cur = conn.executemany(
            "UPDATE alarms SET state = 'queued', batch_id = ? WHERE alarm_id = ?", [(batch_id, i) for i in ids]
        )
        return cur.rowcount


def mark_processed(batch_id: str, path: Optional[Path | str] = None) -> int:
    with _connect(path) as conn:
        cur = conn.execute("UPDATE alarms SET state = 'processed' WHERE batch_id = ?", (batch_id,))
        return cur.rowcount


def list_batches(path: Optional[Path | str] = None) -> list[dict]:
    """One row per batch: id, alarm count, time range and state mix; newest first."""
    with _connect(path) as conn:
        rows = conn.execute(
            """
            SELECT batch_id,
                   COUNT(*)                                        AS alarm_count,
                   MIN(ts)                                         AS first_ts,
                   MAX(ts)                                         AS last_ts,
                   SUM(CASE WHEN severity = 'critical' THEN 1 ELSE 0 END) AS critical_count,
                   SUM(CASE WHEN state = 'processed' THEN 1 ELSE 0 END)   AS processed_count
            FROM alarms WHERE batch_id IS NOT NULL
            GROUP BY batch_id ORDER BY first_ts DESC
            """
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["state"] = "processed" if d["processed_count"] == d["alarm_count"] else "queued"
        out.append(d)
    return out


def counts_by_state(path: Optional[Path | str] = None) -> dict[str, int]:
    with _connect(path) as conn:
        rows = conn.execute("SELECT state, COUNT(*) FROM alarms GROUP BY state").fetchall()
    return {r[0]: r[1] for r in rows}


def latest_ts(path: Optional[Path | str] = None) -> Optional[str]:
    with _connect(path) as conn:
        row = conn.execute("SELECT MAX(ts) FROM alarms").fetchone()
    return row[0] if row and row[0] else None


def clear(path: Optional[Path | str] = None) -> None:
    with _connect(path) as conn:
        conn.execute("DELETE FROM alarms")
