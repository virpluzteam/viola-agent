"""Idempotency records for :func:`viola.notify.send` (SQLite in ``$VIOLA_DATA_DIR``).

One row per ``idempotency_key``: request-body hash, status (``sending`` / ``sent`` /
``failed``), Twilio message SIDs, the result returned to the caller and timestamps.
Rows are kept for 7 days (``RETENTION_S``) and purged lazily.

- ``sent``: the key never sends again; repeats get the stored result.
- ``failed``: nothing was sent (window closed without a template, or Twilio refused),
  so a repeat with the same body may try again.
- ``sending``: another call holds the key; repeats get ``in_progress``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RETENTION_S = 7 * 24 * 3600

SENDING = "sending"
SENT = "sent"
FAILED = "failed"


@dataclass(frozen=True)
class Record:
    key: str
    body_hash: str
    status: str
    message_sids: list[str]
    result: dict[str, Any] | None
    created_at: float
    updated_at: float


def db_path() -> Path:
    raw = (os.environ.get("VIOLA_DB_PATH") or "").strip()
    if raw:
        path = Path(raw).expanduser()
    else:
        from viola.config.paths import default_data_dir

        path = default_data_dir() / "viola.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(db_path(), timeout=10)
    db.execute(
        "CREATE TABLE IF NOT EXISTS notify_idempotency ("
        "key TEXT PRIMARY KEY, body_hash TEXT NOT NULL, status TEXT NOT NULL, "
        "message_sids TEXT NOT NULL DEFAULT '[]', result TEXT, "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS notify_idempotency_created "
        "ON notify_idempotency (created_at)"
    )
    return db


def _row(row: tuple | None) -> Record | None:
    if row is None:
        return None
    key, body_hash, status, sids, result, created, updated = row
    return Record(
        key=key,
        body_hash=body_hash,
        status=status,
        message_sids=json.loads(sids or "[]"),
        result=json.loads(result) if result else None,
        created_at=created,
        updated_at=updated,
    )


def purge_expired(now: float | None = None) -> int:
    cutoff = (now if now is not None else time.time()) - RETENTION_S
    with closing(_db()) as db, db:
        return db.execute(
            "DELETE FROM notify_idempotency WHERE created_at < ?", (cutoff,)
        ).rowcount


def get(key: str) -> Record | None:
    with closing(_db()) as db:
        return _row(
            db.execute(
                "SELECT key, body_hash, status, message_sids, result, created_at, updated_at "
                "FROM notify_idempotency WHERE key = ?",
                (key,),
            ).fetchone()
        )


def claim(key: str, body_hash: str, *, now: float | None = None) -> tuple[bool, Record | None]:
    """Take *key* for sending. Returns ``(True, None)`` or ``(False, existing record)``.

    A ``failed`` record with the same body hash is taken again (nothing was sent).
    Both steps are single atomic statements, so two concurrent callers never both win.
    """
    now = now if now is not None else time.time()
    purge_expired(now)
    with closing(_db()) as db, db:
        inserted = db.execute(
            "INSERT OR IGNORE INTO notify_idempotency "
            "(key, body_hash, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (key, body_hash, SENDING, now, now),
        ).rowcount
        if inserted:
            return True, None
        retaken = db.execute(
            "UPDATE notify_idempotency SET status = ?, updated_at = ? "
            "WHERE key = ? AND status = ? AND body_hash = ?",
            (SENDING, now, key, FAILED, body_hash),
        ).rowcount
        if retaken:
            return True, None
    return False, get(key)


def finish(
    key: str,
    status: str,
    *,
    message_sids: list[str] | None = None,
    result: dict[str, Any] | None = None,
    now: float | None = None,
) -> None:
    now = now if now is not None else time.time()
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE notify_idempotency SET status = ?, message_sids = ?, result = ?, "
            "updated_at = ? WHERE key = ?",
            (status, json.dumps(message_sids or []), json.dumps(result) if result else None,
             now, key),
        )
