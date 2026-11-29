from __future__ import annotations

import json
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from homelab_log_watcher.config import Config
from homelab_log_watcher.fingerprint import normalize_line
from homelab_log_watcher.server import QUERY_TOKEN_ERROR, SuppressionServer, parse_minutes
from homelab_log_watcher.state import StateStore
from homelab_log_watcher.watcher import (
    AlertProcessor,
    DockerLogWatcher,
    HomelabNotifier,
    LogMatcher,
    expected_stream_close,
)


class FakeClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 5, 3, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)


class FakeNotifier:
    def __init__(self) -> None:
        self.calls = []

    def notify(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"ok": True}


class FakeIncidentEmitter:
    def __init__(self) -> None:
        self.calls = []

    def configured(self) -> bool:
        return True

    def send(self, alert: object, *, detected_at: object) -> None:
        self.calls.append((alert, detected_at))


def make_config(path: Path, *, phone_notifications_enabled: bool = True) -> Config:
    return Config(
        state_path=path,
        match_patterns=("ERROR", "WARN"),
        ignored_containers=("homelab-log-watcher",),
        fingerprint_cooldown_seconds=86400,
        global_window_seconds=3600,
        global_max_notifications=1,
        phone_notifications_enabled=phone_notifications_enabled,
        incident_cooldown_seconds=86400,
        incident_webhook_url=None,
        incident_webhook_token=None,
        startup_backfill_seconds=30,
        public_url=None,
        action_token=None,
        mute_minutes=720,
        issue_snooze_minutes=1440,
        service_snooze_minutes=720,
        global_snooze_minutes=720,
        service_host="127.0.0.1",
        service_port=8093,
        log_level="INFO",
    )


class FingerprintTests(TestCase):
    def test_normalization_removes_volatile_values(self) -> None:
        first = "2026-05-03T12:00:01Z ERROR request_id=abc123 user=42 failed after 10.5 seconds"
        second = "2026-05-03T12:00:02Z ERROR request_id=xyz789 user=43 failed after 11.9 seconds"

        self.assertEqual(normalize_line(first), normalize_line(second))


class ProcessorTests(TestCase):
    def make_processor(self):
        tmp = tempfile.TemporaryDirectory()
        state_path = Path(tmp.name) / "state.json"
        clock = FakeClock()
        fake_notifier = FakeNotifier()
        processor = AlertProcessor(
            config=make_config(state_path),
            state=StateStore(state_path),
            notifier=HomelabNotifier(fake_notifier.notify),
            now_func=clock.now,
        )
        matcher = LogMatcher(("ERROR", "WARN"))
        return tmp, clock, fake_notifier, processor, matcher

    def test_fingerprint_cooldown_suppresses_repeat(self) -> None:
        tmp, clock, fake_notifier, processor, matcher = self.make_processor()
        self.addCleanup(tmp.cleanup)

        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed to call Home Assistant",
        )
        assert alert is not None

        self.assertTrue(processor.process(alert))
        self.assertFalse(processor.process(alert))
        self.assertEqual(len(fake_notifier.calls), 1)

        clock.advance(86401)
        self.assertTrue(processor.process(alert))
        self.assertEqual(len(fake_notifier.calls), 2)
        self.assertIn("Suppressed repeats: 1", fake_notifier.calls[-1][0][1])

    def test_global_rate_limit_caps_unique_alerts(self) -> None:
        tmp, _clock, fake_notifier, processor, matcher = self.make_processor()
        self.addCleanup(tmp.cleanup)

        for index in range(4):
            alert = matcher.match(
                container_id=str(index),
                container_name=f"service-{index}",
                image="image",
                line=f"ERROR unique failure {index}",
            )
            assert alert is not None
            processor.process(alert)

        self.assertEqual(len(fake_notifier.calls), 1)

    def test_global_manual_snooze_suppresses_phone_notifications(self) -> None:
        tmp, clock, fake_notifier, processor, matcher = self.make_processor()
        self.addCleanup(tmp.cleanup)
        processor.state.add_suppression(scope="global", now=clock.now(), minutes=720)

        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed to call Home Assistant",
        )
        assert alert is not None

        self.assertFalse(processor.process(alert))
        self.assertEqual(len(fake_notifier.calls), 0)

    def test_incident_webhook_is_not_blocked_by_phone_snooze(self) -> None:
        tmp, clock, fake_notifier, processor, matcher = self.make_processor()
        self.addCleanup(tmp.cleanup)
        fake_incidents = FakeIncidentEmitter()
        processor.incident_emitter = fake_incidents
        processor.state.add_suppression(scope="global", now=clock.now(), minutes=720)

        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed to call Home Assistant",
        )
        assert alert is not None

        self.assertFalse(processor.process(alert))
        self.assertEqual(len(fake_notifier.calls), 0)
        self.assertEqual(len(fake_incidents.calls), 1)
        self.assertFalse(processor.process(alert))
        self.assertEqual(len(fake_incidents.calls), 1)

    def test_phone_notifications_can_be_disabled_without_blocking_incidents(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_path = Path(tmp.name) / "state.json"
        clock = FakeClock()
        fake_notifier = FakeNotifier()
        fake_incidents = FakeIncidentEmitter()
        processor = AlertProcessor(
            config=make_config(state_path, phone_notifications_enabled=False),
            state=StateStore(state_path),
            notifier=HomelabNotifier(fake_notifier.notify),
            incident_emitter=fake_incidents,
            now_func=clock.now,
        )
        matcher = LogMatcher(("ERROR",))
        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed to call Home Assistant",
        )
        assert alert is not None

        self.assertFalse(processor.process(alert))
        self.assertEqual(fake_notifier.calls, [])
        self.assertEqual(len(fake_incidents.calls), 1)


class NotificationButtonTests(TestCase):
    def test_notification_title_and_message_fields(self) -> None:
        fake_notifier = FakeNotifier()
        notifier = HomelabNotifier(fake_notifier.notify)
        matcher = LogMatcher(("ERROR",))
        occurred_at = datetime(2026, 5, 3, 4, 12, 32, tzinfo=UTC)
        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed",
            occurred_at=occurred_at,
        )
        assert alert is not None

        notifier.send(alert, suppressed_count=0, global_suppressed_count=0)

        title = fake_notifier.calls[0][0][0]
        message = fake_notifier.calls[0][0][1]
        self.assertEqual(title, "log watcher - plant-monitor")
        self.assertIn("Timestamp: 2026-05-03T04:12:32+00:00", message)
        self.assertIn("Log level: ERROR", message)
        self.assertIn("Message: ERROR request_id=1 failed", message)

    def test_suppression_buttons_are_uri_buttons_when_configured(self) -> None:
        fake_notifier = FakeNotifier()
        notifier = HomelabNotifier(
            fake_notifier.notify,
            action_base_url="http://nasfeo:8093/",
            action_token="secret",
            mute_minutes=720,
            issue_snooze_minutes=1440,
            service_snooze_minutes=720,
            global_snooze_minutes=720,
        )
        matcher = LogMatcher(("ERROR",))
        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed",
        )
        assert alert is not None

        notifier.send(alert, suppressed_count=0, global_suppressed_count=0)

        buttons = fake_notifier.calls[0][1]["buttons"]
        self.assertEqual(buttons[0]["action"], "URI")
        self.assertEqual(buttons[0]["title"], "Snooze issue 24h")
        self.assertIn("scope=fingerprint", buttons[0]["uri"])
        self.assertIn("minutes=1440", buttons[0]["uri"])
        self.assertEqual(buttons[1]["title"], "Snooze service 12h")
        self.assertIn("scope=container", buttons[1]["uri"])
        self.assertIn("minutes=720", buttons[1]["uri"])
        self.assertEqual(buttons[2]["title"], "Snooze all 12h")
        self.assertIn("scope=global", buttons[2]["uri"])
        for button in buttons:
            parsed = urlsplit(button["uri"])
            self.assertNotIn("token", parse_qs(parsed.query))
            self.assertEqual(parse_qs(parsed.fragment).get("token"), ["secret"])

    def test_suppression_button_token_stays_out_of_the_query_string(self) -> None:
        fake_notifier = FakeNotifier()
        notifier = HomelabNotifier(
            fake_notifier.notify,
            action_base_url="http://nasfeo:8093",
            action_token="a&b=c",
        )
        matcher = LogMatcher(("ERROR",))
        alert = matcher.match(
            container_id="abc",
            container_name="plant-monitor",
            image="image",
            line="ERROR request_id=1 failed",
        )
        assert alert is not None

        notifier.send(alert, suppressed_count=0, global_suppressed_count=0)

        uri = fake_notifier.calls[0][1]["buttons"][2]["uri"]
        parsed = urlsplit(uri)
        self.assertNotIn("token", parse_qs(parsed.query))
        self.assertNotIn("a&b=c", parsed.query)
        self.assertEqual(parse_qs(parsed.fragment).get("token"), ["a&b=c"])


class ServerHelperTests(TestCase):
    def test_parse_minutes_falls_back_to_default(self) -> None:
        self.assertEqual(parse_minutes(None, 60), 60)
        self.assertEqual(parse_minutes("bad", 60), 60)
        self.assertEqual(parse_minutes("-1", 60), 0)

    def test_expected_stream_close_matches_container_removal(self) -> None:
        self.assertTrue(
            expected_stream_close(
                RuntimeError("can not get logs from container which is dead or marked for removal")
            )
        )
        self.assertFalse(expected_stream_close(RuntimeError("connection reset by peer")))


class ServerEndpointTests(TestCase):
    def stop_server(self, server: SuppressionServer) -> None:
        assert server.httpd is not None
        assert server.thread is not None
        server.httpd.shutdown()
        server.httpd.server_close()
        server.thread.join()

    def start_server(self) -> tuple[tempfile.TemporaryDirectory[str], SuppressionServer, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_path = Path(tmp.name) / "state.json"
        server = SuppressionServer(
            config=Config(
                state_path=state_path,
                match_patterns=("ERROR", "WARN"),
                ignored_containers=("homelab-log-watcher",),
                fingerprint_cooldown_seconds=86400,
                global_window_seconds=3600,
                global_max_notifications=1,
                phone_notifications_enabled=True,
                incident_cooldown_seconds=86400,
                incident_webhook_url=None,
                incident_webhook_token=None,
                startup_backfill_seconds=30,
                public_url="http://127.0.0.1",
                action_token="secret",
                mute_minutes=720,
                issue_snooze_minutes=1440,
                service_snooze_minutes=720,
                global_snooze_minutes=720,
                service_host="127.0.0.1",
                service_port=0,
                log_level="INFO",
            ),
            state=StateStore(state_path),
        )
        server.start()
        assert server.httpd is not None
        assert server.thread is not None
        self.addCleanup(self.stop_server, server)
        return tmp, server, f"http://127.0.0.1:{server.httpd.server_address[1]}"

    def test_docs_endpoint_returns_html_summary(self) -> None:
        _tmp, _server, base_url = self.start_server()

        with urlopen(f"{base_url}/docs") as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "text/html")

        self.assertIn("homelab-log-watcher", body)
        self.assertIn("/health", body)
        self.assertIn("/openapi.json", body)
        self.assertIn("/v1/suppress", body)

    def test_openapi_endpoint_returns_service_schema(self) -> None:
        _tmp, _server, base_url = self.start_server()

        with urlopen(f"{base_url}/openapi.json") as response:
            body = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "application/json")

        self.assertEqual(body["openapi"], "3.1.0")
        self.assertEqual(
            body["paths"]["/health"]["get"]["responses"]["200"]["description"], "Service health"
        )
        self.assertEqual(
            body["paths"]["/docs"]["get"]["responses"]["200"]["description"],
            "Service documentation",
        )
        post = body["paths"]["/v1/suppress"]["post"]
        self.assertEqual(post["security"], [{"BearerAuth": []}, {"ActionTokenHeader": []}])
        self.assertNotIn("token", [item["name"] for item in post["parameters"]])
        self.assertEqual(body["components"]["securitySchemes"]["BearerAuth"]["scheme"], "bearer")
        self.assertEqual(body["components"]["securitySchemes"]["ActionTokenHeader"]["in"], "header")
        self.assertNotIn(
            "token",
            [item["name"] for item in body["paths"]["/v1/suppress"]["get"]["parameters"]],
        )

    def exchange(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, bytes]:
        request = Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urlopen(request) as response:
                return response.status, response.headers.get_content_type(), response.read()
        except HTTPError as exc:
            return exc.code, exc.headers.get_content_type(), exc.read()

    def test_post_body_and_header_create_suppression_without_a_query_token(self) -> None:
        _tmp, server, base_url = self.start_server()
        status, content_type, raw = self.exchange(
            f"{base_url}/v1/suppress",
            method="POST",
            data=json.dumps({"token": "secret", "scope": "global", "minutes": 15}).encode(),
            headers={"Content-Type": "application/json"},
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/json")
        self.assertEqual(body["suppression"]["scope"], "global")

        status, _content_type, raw = self.exchange(
            f"{base_url}/v1/suppress?scope=container&container=plant-monitor&minutes=5",
            method="POST",
            data=b"",
            headers={"Authorization": "Bearer secret", "Content-Type": "application/json"},
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(body["suppression"]["container"], "plant-monitor")

        status, _content_type, raw = self.exchange(
            f"{base_url}/v1/suppress",
            method="POST",
            data=b"scope=pattern&pattern=known&minutes=1&token=secret",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(body["suppression"]["scope"], "pattern")
        self.assertEqual(len(server.state.data["suppressions"]), 3)

    def test_get_with_query_token_does_not_suppress(self) -> None:
        _tmp, server, base_url = self.start_server()
        status, content_type, raw = self.exchange(
            f"{base_url}/v1/suppress?token=secret&scope=global&minutes=720"
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 401)
        self.assertEqual(content_type, "application/json")
        self.assertEqual(body["error"], QUERY_TOKEN_ERROR)
        self.assertEqual(server.state.data["suppressions"], [])

        status, _content_type, raw = self.exchange(
            f"{base_url}/v1/suppress?token=secret&scope=global&minutes=720",
            method="POST",
            data=json.dumps({"scope": "global"}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret"},
        )
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], QUERY_TOKEN_ERROR)
        self.assertEqual(server.state.data["suppressions"], [])

        status, content_type, raw = self.exchange(
            f"{base_url}/v1/suppress?scope=global&minutes=720"
        )
        page = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        self.assertIn("window.location.hash", page)
        self.assertIn('method: "POST"', page)
        self.assertIn("application/json", page)
        self.assertNotIn("secret", page)
        self.assertEqual(server.state.data["suppressions"], [])


class StreamRetryTests(TestCase):
    def test_failed_phone_send_keeps_the_stream_alive_and_retries(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_path = Path(tmp.name) / "state.json"
        clock = FakeClock()
        sleeps: list[float] = []
        started = threading.Event()
        release = threading.Event()

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            started.set()
            self.assertTrue(release.wait(timeout=2))

        class FlakyNotifier:
            def __init__(self) -> None:
                self.calls = 0

            def notify(self, *_args: object, **_kwargs: object) -> dict[str, bool]:
                self.calls += 1
                if self.calls < 3:
                    raise RuntimeError("phone send failed")
                return {"ok": True}

        flaky = FlakyNotifier()
        config = make_config(state_path)
        processor = AlertProcessor(
            config=config,
            state=StateStore(state_path),
            notifier=HomelabNotifier(flaky.notify),
            now_func=clock.now,
            sleep_func=sleep,
        )
        watcher = DockerLogWatcher(
            docker_client=object(),
            config=config,
            matcher=LogMatcher(("ERROR",)),
            processor=processor,
        )

        class FakeContainer:
            def __init__(self) -> None:
                self.name = "plant-monitor"
                self.id = "abc"
                self.lines_read = 0

            def logs(self, **_kwargs: object):
                for line in (b"ERROR first failure\n", b"ERROR second still streaming\n"):
                    self.lines_read += 1
                    yield line

        container = FakeContainer()
        thread = threading.Thread(target=watcher._stream_container, args=(container, 30))
        thread.start()
        self.addCleanup(release.set)
        self.addCleanup(lambda: thread.join(timeout=2))
        self.assertTrue(started.wait(2))
        self.assertTrue(thread.is_alive())
        self.assertEqual(container.lines_read, 1)
        release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(container.lines_read, 2)
        self.assertEqual(flaky.calls, 3)
        self.assertEqual(sleeps, [1, 2])
