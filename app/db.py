"""SQLite persistence.

Deliberately boring: one table for remediation attempts, one for an append-only
event log. The event log is what makes the dashboard's throughput and
lead-time numbers possible, so nothing is ever updated in place there.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS remediations (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number      INTEGER NOT NULL,
    issue_title       TEXT    NOT NULL,
    issue_url         TEXT    NOT NULL,
    repo              TEXT    NOT NULL,
    category          TEXT    NOT NULL DEFAULT 'unknown',
    severity          TEXT    NOT NULL DEFAULT 'unknown',
    session_id        TEXT,
    session_url       TEXT,
    status            TEXT    NOT NULL DEFAULT 'pending',
    status_enum       TEXT,
    pr_url            TEXT,
    structured_output TEXT,
    failure_reason    TEXT,
    dispatched_at     TEXT,
    completed_at      TEXT,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    UNIQUE (repo, issue_number)
);

CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    remediation_id INTEGER,
    kind           TEXT NOT NULL,
    detail         TEXT,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_remediations_status  ON remediations(status);
CREATE INDEX IF NOT EXISTS idx_remediations_session ON remediations(session_id);
CREATE INDEX IF NOT EXISTS idx_events_remediation   ON events(remediation_id);
"""

# Terminal states. Everything else is considered in-flight.
TERMINAL_STATUSES = {"succeeded", "failed", "timed_out", "cancelled"}

_db_path = "data/autofix.db"


def configure(path: str) -> None:
    global _db_path
    _db_path = path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        Path(_db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(_db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


@contextmanager
def cursor() -> Iterator[sqlite3.Cursor]:
    conn = _connect()
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def init(path: str | None = None) -> None:
    if path:
        configure(path)
    with cursor() as cur:
        cur.executescript(SCHEMA)


def log_event(remediation_id: int | None, kind: str, detail: Any = None) -> None:
    payload = detail if isinstance(detail, str) or detail is None else json.dumps(detail)
    with cursor() as cur:
        cur.execute(
            "INSERT INTO events (remediation_id, kind, detail, created_at)"
            " VALUES (?, ?, ?, ?)",
            (remediation_id, kind, payload, now()),
        )


def get_by_issue(repo: str, issue_number: int) -> sqlite3.Row | None:
    with cursor() as cur:
        cur.execute(
            "SELECT * FROM remediations WHERE repo = ? AND issue_number = ?",
            (repo, issue_number),
        )
        return cur.fetchone()


def claim_issue(
    *,
    repo: str,
    issue_number: int,
    issue_title: str,
    issue_url: str,
    category: str,
    severity: str,
) -> int | None:
    """Insert a pending remediation row.

    Returns the new row id, or None if this issue was already claimed. The
    UNIQUE constraint on (repo, issue_number) is what makes the dispatcher
    idempotent: GitHub retries webhooks, and the issue poller and the webhook
    can both see the same issue.
    """
    ts = now()
    with cursor() as cur:
        cur.execute(
            "INSERT OR IGNORE INTO remediations"
            " (issue_number, issue_title, issue_url, repo, category, severity,"
            "  status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (issue_number, issue_title, issue_url, repo, category, severity, ts, ts),
        )
        if cur.rowcount == 0:
            return None
        return cur.lastrowid


def mark_dispatched(rid: int, session_id: str, session_url: str) -> None:
    with cursor() as cur:
        cur.execute(
            "UPDATE remediations SET session_id = ?, session_url = ?,"
            " status = 'running', dispatched_at = ?, updated_at = ?"
            " WHERE id = ?",
            (session_id, session_url, now(), now(), rid),
        )


def update_from_session(
    rid: int,
    *,
    status: str,
    status_enum: str | None,
    pr_url: str | None,
    structured_output: dict | None,
    failure_reason: str | None = None,
) -> None:
    completed = now() if status in TERMINAL_STATUSES else None
    with cursor() as cur:
        cur.execute(
            "UPDATE remediations SET status = ?, status_enum = ?, pr_url = ?,"
            " structured_output = ?, failure_reason = ?,"
            " completed_at = COALESCE(completed_at, ?), updated_at = ?"
            " WHERE id = ?",
            (
                status,
                status_enum,
                pr_url,
                json.dumps(structured_output) if structured_output else None,
                failure_reason,
                completed,
                now(),
                rid,
            ),
        )


def set_status(rid: int, status: str, failure_reason: str | None = None) -> None:
    completed = now() if status in TERMINAL_STATUSES else None
    with cursor() as cur:
        cur.execute(
            "UPDATE remediations SET status = ?, failure_reason = ?,"
            " completed_at = COALESCE(completed_at, ?), updated_at = ?"
            " WHERE id = ?",
            (status, failure_reason, completed, now(), rid),
        )


def in_flight() -> list[sqlite3.Row]:
    """Rows with a live Devin session that still needs polling."""
    with cursor() as cur:
        cur.execute(
            "SELECT * FROM remediations"
            " WHERE session_id IS NOT NULL AND status NOT IN"
            " ('succeeded', 'failed', 'timed_out', 'cancelled')"
            " ORDER BY dispatched_at ASC"
        )
        return cur.fetchall()


def pending() -> list[sqlite3.Row]:
    with cursor() as cur:
        cur.execute(
            "SELECT * FROM remediations WHERE status = 'pending'"
            " ORDER BY created_at ASC"
        )
        return cur.fetchall()


def count_active() -> int:
    with cursor() as cur:
        cur.execute("SELECT COUNT(*) AS c FROM remediations WHERE status = 'running'")
        return cur.fetchone()["c"]


def delete_remediation(rid: int) -> None:
    """Drop a claim row. Used only to release claims stuck before dispatch."""
    with cursor() as cur:
        cur.execute("DELETE FROM remediations WHERE id = ?", (rid,))


def all_remediations(limit: int = 200) -> list[sqlite3.Row]:
    with cursor() as cur:
        cur.execute(
            "SELECT * FROM remediations ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return cur.fetchall()


def recent_events(limit: int = 50) -> list[sqlite3.Row]:
    with cursor() as cur:
        cur.execute(
            "SELECT e.*, r.issue_number, r.issue_title FROM events e"
            " LEFT JOIN remediations r ON r.id = e.remediation_id"
            " ORDER BY e.id DESC LIMIT ?",
            (limit,),
        )
        return cur.fetchall()
