"""Durable queue for incident webhooks the SRE agent did not accept."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError

LOGGER = logging.getLogger("homelab-log-watcher.outbox")

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def retryable(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code in RETRYABLE_STATUS
    return isinstance(exc, URLError | TimeoutError | ConnectionError | OSError)


@dataclass(frozen=True)
class QueuedIncident:
    id: int
    fingerprint: str
    body: bytes
    attempts: int
    queued_at: datetime


class IncidentOutbox:
    def __init__(
        self,
        path: Path,
        *,
        initial_backoff_seconds: float = 30,
        max_backoff_seconds: float = 1800,
        max_age_seconds: float = 7 * 86400,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.initial_backoff_seconds = initial_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.max_age_seconds = max_age_seconds
        self.lock = threading.Lock()
        self.connection = sqlite3.connect(str(path), check_same_thread=False)
        with self.lock, self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    body BLOB NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    queued_at TEXT NOT NULL,
                    next_attempt_at TEXT NOT NULL,
                    last_error TEXT
                )
                """
            )

    def enqueue(self, *, fingerprint: str, body: bytes, now: datetime, error: str) -> None:
        next_at = now + timedelta(seconds=self.initial_backoff_seconds)
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT INTO outbox (fingerprint, body, attempts, queued_at, next_attempt_at, last_error)"
                " VALUES (?, ?, 1, ?, ?, ?)",
                (fingerprint, body, now.isoformat(), next_at.isoformat(), error),
            )

    def pending_count(self) -> int:
        with self.lock:
            return int(self.connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

    def due(self, now: datetime, limit: int = 50) -> list[QueuedIncident]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT id, fingerprint, body, attempts, queued_at FROM outbox"
                " WHERE next_attempt_at <= ? ORDER BY id LIMIT ?",
                (now.isoformat(), limit),
            ).fetchall()
        return [
            QueuedIncident(
                id=row[0],
                fingerprint=row[1],
                body=bytes(row[2]),
                attempts=row[3],
                queued_at=datetime.fromisoformat(row[4]),
            )
            for row in rows
        ]

    def delete(self, item_id: int) -> None:
        with self.lock, self.connection:
            self.connection.execute("DELETE FROM outbox WHERE id = ?", (item_id,))

    def reschedule(self, item: QueuedIncident, *, now: datetime, error: str) -> None:
        delay = min(self.initial_backoff_seconds * (2**item.attempts), self.max_backoff_seconds)
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ? WHERE id = ?",
                ((now + timedelta(seconds=delay)).isoformat(), error, item.id),
            )

    def drain(self, post: Callable[[bytes], None], now: datetime) -> tuple[int, int]:
        """Retries due items. Returns (delivered, dropped)."""
        delivered = dropped = 0
        for item in self.due(now):
            if (now - item.queued_at).total_seconds() > self.max_age_seconds:
                LOGGER.error(
                    "Dropped queued incident fingerprint=%s after %d attempts: older than %ds",
                    item.fingerprint[:12],
                    item.attempts,
                    int(self.max_age_seconds),
                )
                self.delete(item.id)
                dropped += 1
                continue
            try:
                post(item.body)
            except OSError as exc:
                if not retryable(exc):
                    LOGGER.error(
                        "Dropped queued incident fingerprint=%s: %s is not retryable",
                        item.fingerprint[:12],
                        describe(exc),
                    )
                    self.delete(item.id)
                    dropped += 1
                    continue
                self.reschedule(item, now=now, error=describe(exc))
                continue
            self.delete(item.id)
            delivered += 1
            LOGGER.info(
                "Delivered queued incident fingerprint=%s after %d attempts",
                item.fingerprint[:12],
                item.attempts + 1,
            )
        return delivered, dropped


def describe(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    return type(exc).__name__
