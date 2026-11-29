from __future__ import annotations

import json
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import TestCase
from urllib.error import HTTPError

from homelab_log_watcher.fingerprint import fingerprint, normalize_line
from homelab_log_watcher.outbox import IncidentOutbox
from homelab_log_watcher.watcher import Alert, IncidentEmitter


class Clock:
    def __init__(self) -> None:
        self.current = datetime(2026, 11, 29, 19, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class FlakyAgent:
    """An SRE agent stand-in that answers with the queued status codes, then 200."""

    def __init__(self, statuses: list[int]) -> None:
        self.statuses = statuses
        self.received: list[dict] = []
        agent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                status = agent.statuses.pop(0) if agent.statuses else 200
                if status == 200:
                    agent.received.append(body)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1/incidents"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def alert(line: str = "ERROR boom") -> Alert:
    normalized = normalize_line(line)
    return Alert(
        container_id="c1",
        container_name="plant-monitor",
        image="ghcr.io/feocco/plant-monitor:latest",
        severity="ERROR",
        matched_pattern="ERROR",
        line=line,
        normalized_line=normalized,
        fingerprint=fingerprint("plant-monitor", "ERROR", normalized),
        occurred_at=datetime(2026, 11, 29, 19, 0, tzinfo=UTC),
    )


class OutboxTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.path = Path(self.tmp.name) / "incident-outbox.sqlite3"

    def emitter(self, agent: FlakyAgent) -> IncidentEmitter:
        return IncidentEmitter(
            webhook_url=agent.url,
            token="t",
            outbox=IncidentOutbox(self.path, initial_backoff_seconds=30),
            now_func=self.clock.now,
        )

    def test_503_is_queued_on_disk_and_delivered_on_retry(self) -> None:
        agent = FlakyAgent([503, 503])
        self.addCleanup(agent.close)
        emitter = self.emitter(agent)

        self.assertEqual(emitter.send(alert(), detected_at=self.clock.now()), "queued")
        self.assertEqual(agent.received, [])

        # A restart keeps the queue: reopen it from the same file.
        reopened = IncidentEmitter(
            webhook_url=agent.url,
            token="t",
            outbox=IncidentOutbox(self.path, initial_backoff_seconds=30),
            now_func=self.clock.now,
        )
        self.assertEqual(reopened.drain_outbox(), (0, 0), "not due before the backoff")
        self.clock.advance(31)
        self.assertEqual(reopened.drain_outbox(), (0, 0), "second 503 reschedules")
        self.clock.advance(61)
        self.assertEqual(reopened.drain_outbox(), (1, 0))
        self.assertEqual(len(agent.received), 1)
        self.assertEqual(agent.received[0]["incident"]["container_name"], "plant-monitor")
        assert reopened.outbox is not None
        self.assertEqual(reopened.outbox.pending_count(), 0)

    def test_unreachable_agent_is_queued(self) -> None:
        emitter = IncidentEmitter(
            webhook_url="http://127.0.0.1:9/v1/incidents",
            token=None,
            timeout_seconds=1,
            outbox=IncidentOutbox(self.path),
            now_func=self.clock.now,
        )
        self.assertEqual(emitter.send(alert(), detected_at=self.clock.now()), "queued")

    def test_401_is_not_queued(self) -> None:
        agent = FlakyAgent([401])
        self.addCleanup(agent.close)
        emitter = self.emitter(agent)
        with self.assertRaises(HTTPError):
            emitter.send(alert(), detected_at=self.clock.now())
        assert emitter.outbox is not None
        self.assertEqual(emitter.outbox.pending_count(), 0)

    def test_items_older_than_max_age_are_dropped(self) -> None:
        outbox = IncidentOutbox(self.path, initial_backoff_seconds=1, max_age_seconds=60)
        outbox.enqueue(fingerprint="f" * 64, body=b"{}", now=self.clock.now(), error="HTTP 503")
        self.clock.advance(120)
        self.assertEqual(outbox.drain(lambda body: None, self.clock.now()), (0, 1))


class FingerprintTests(TestCase):
    def test_timestamps_ids_ips_and_ports_do_not_change_the_fingerprint(self) -> None:
        first = (
            "2026-11-09T16:52:53.325718481Z aiohttp.client_exceptions.ClientConnectorError: "
            "Cannot connect to host 192.168.1.159:8123 ssl:default request_id=ab12 "
            "session 3f2b9c1e-1111-4a4a-9b9b-123456789abc pid [306078]"
        )
        second = (
            "2026-11-10T01:02:03.000000001-04:00 aiohttp.client_exceptions.ClientConnectorError: "
            "Cannot connect to host 10.0.0.7:443 ssl:default request_id=zz99 "
            "session 0e0e0e0e-2222-4b4b-8c8c-abcdefabcdef pid [12]"
        )
        self.assertEqual(normalize_line(first), normalize_line(second))
        self.assertNotIn("192.168", normalize_line(first))
        self.assertNotIn("8123", normalize_line(first))

    def test_different_errors_keep_different_fingerprints(self) -> None:
        self.assertNotEqual(
            normalize_line("ERROR column url does not exist"),
            normalize_line("ERROR relation episodes does not exist"),
        )
