"""SQLite access for tickets.db. ``idempotency_key`` is UNIQUE: creation never duplicates."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import config
from common.models import TicketRequest
from common.timeutil import utcnow_iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id            TEXT PRIMARY KEY,
    idempotency_key      TEXT NOT NULL UNIQUE,
    title                TEXT NOT NULL,
    root_node            TEXT NOT NULL,
    incident_type        TEXT NOT NULL,
    priority             TEXT NOT NULL,
    affected_subscribers INTEGER NOT NULL,
    confidence           REAL NOT NULL,
    dispatch_team        TEXT NOT NULL,
    dispatch_status      TEXT NOT NULL,
    status               TEXT NOT NULL,
    alarm_ids            TEXT NOT NULL,
    summary              TEXT NOT NULL,
    approved_by          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
"""


def _path(path: Optional[Path | str]) -> Path:
    return Path(path) if path is not None else config.TICKETS_DB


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


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["alarm_ids"] = json.loads(d["alarm_ids"])
    d["alarm_count"] = len(d["alarm_ids"])
    return d


def create_ticket(req: TicketRequest, path: Optional[Path | str] = None) -> tuple[str, bool]:
    """Insert a ticket. Returns ``(ticket_id, created)``.

    A repeated ``idempotency_key`` returns the existing ticket id with ``created=False``
    and changes nothing. Safe under concurrency: the UNIQUE constraint decides.
    """
    now = utcnow_iso()
    ticket_id = f"TCK-{uuid.uuid4().hex[:8].upper()}"
    with _connect(path) as conn:
        cur = conn.execute(
            """
            INSERT INTO tickets (ticket_id, idempotency_key, title, root_node, incident_type, priority,
                                 affected_subscribers, confidence, dispatch_team, dispatch_status, status,
                                 alarm_ids, summary, approved_by, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(idempotency_key) DO NOTHING
            """,
            (
                ticket_id, req.idempotency_key, req.title, req.root_node, req.incident_type, req.priority,
                int(req.affected_subscribers), float(req.confidence), req.dispatch_team, req.dispatch_status,
                req.dispatch_status, json.dumps(list(req.alarm_ids)), req.summary, req.approved_by, now, now,
            ),
        )
        if cur.rowcount == 1:
            return ticket_id, True
        existing = conn.execute(
            "SELECT ticket_id FROM tickets WHERE idempotency_key = ?", (req.idempotency_key,)
        ).fetchone()
        return existing["ticket_id"], False


def get_ticket(ticket_id: str, path: Optional[Path | str] = None) -> Optional[dict]:
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    return _row(row) if row else None


def get_ticket_by_key(idempotency_key: str, path: Optional[Path | str] = None) -> Optional[dict]:
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM tickets WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    return _row(row) if row else None


def list_tickets(status: Optional[str] = None, path: Optional[Path | str] = None) -> list[dict]:
    with _connect(path) as conn:
        if status:
            rows = conn.execute("SELECT * FROM tickets WHERE status = ? ORDER BY created_at DESC", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tickets ORDER BY created_at DESC").fetchall()
    return [_row(r) for r in rows]


def update_status(ticket_id: str, status: str, approved_by: Optional[str] = None,
                  path: Optional[Path | str] = None) -> Optional[dict]:
    """Change a ticket's lifecycle status. Moving out of ``awaiting_bulk_approval`` into
    ``dispatched``/``rejected`` also updates ``dispatch_status``."""
    with _connect(path) as conn:
        conn.execute(
            """
            UPDATE tickets SET status = ?,
                   dispatch_status = CASE WHEN ? IN ('dispatched', 'rejected') THEN ? ELSE dispatch_status END,
                   approved_by = COALESCE(?, approved_by),
                   updated_at = ?
            WHERE ticket_id = ?
            """,
            (status, status, status, approved_by, utcnow_iso(), ticket_id),
        )
    return get_ticket(ticket_id, path)


def count(path: Optional[Path | str] = None) -> int:
    with _connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]


def clear(path: Optional[Path | str] = None) -> None:
    with _connect(path) as conn:
        conn.execute("DELETE FROM tickets")
