#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import queue
import secrets
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
PYTHON = ROOT / ".venv" / "bin" / "python"
API_VERSION = "1.44"
PLANT_ID = "a" * 64
IGNORED_ID = "b" * 64
PLANT_NAME = "plant-monitor"
IGNORED_NAME = "homelab-log-watcher"
PLANT_IMAGE = "ghcr.io/feocco/plant-monitor:latest"
IGNORED_IMAGE = "ghcr.io/feocco/homelab-log-watcher:latest"
ERROR_LINE = "ERROR soil sensor failed"
INFO_LINE = "INFO watcher heartbeat ok"
SECOND_ERROR = "ERROR pump controller offline"
IGNORED_LINE = "ERROR ignored container should stay quiet"


class VerifyFailure(RuntimeError):
    pass


class Transcript:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    def line(self, text: str) -> None:
        print(text, flush=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def redact(text: str, secrets_to_hide: list[str]) -> str:
    cleaned = text
    for secret in secrets_to_hide:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


@dataclass
class ContainerSpec:
    container_id: str
    name: str
    image: str
    lines: queue.Queue[str] = field(default_factory=queue.Queue)
    log_requests: int = 0
    lines_sent: int = 0


@dataclass
class NotifyCall:
    title: str
    message: str
    button_titles: list[str]
    button_scopes: list[str]
    button_query_has_token: bool
    button_fragment_tokens: int


@dataclass
class IncidentCall:
    container_name: str
    line: str
    severity: str


@dataclass
class DockerState:
    containers: dict[str, ContainerSpec]
    stop: threading.Event = field(default_factory=threading.Event)
    unknown_paths: list[str] = field(default_factory=list)


@dataclass
class BrokerState:
    token: str
    calls: list[NotifyCall] = field(default_factory=list)
    wrong_auth: int = 0
    unknown_paths: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class IncidentState:
    token: str
    calls: list[IncidentCall] = field(default_factory=list)
    wrong_auth: int = 0
    unknown_paths: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


class DockerServer(ThreadingHTTPServer):
    daemon_threads = True
    state: DockerState

    def __init__(self, state: DockerState) -> None:
        super().__init__(("127.0.0.1", 0), DockerHandler)
        self.state = state


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    state: BrokerState

    def __init__(self, state: BrokerState) -> None:
        super().__init__(("127.0.0.1", 0), BrokerHandler)
        self.state = state


class IncidentServer(ThreadingHTTPServer):
    daemon_threads = True
    state: IncidentState

    def __init__(self, state: IncidentState) -> None:
        super().__init__(("127.0.0.1", 0), IncidentHandler)
        self.state = state


def server_port(server: ThreadingHTTPServer) -> int:
    address = server.server_address
    if isinstance(address, tuple) and len(address) >= 2 and isinstance(address[1], int):
        return address[1]
    raise VerifyFailure("loopback server did not bind a port")


def write_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0"))
    raw = handler.rfile.read(length) if length else b""
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise VerifyFailure("expected a JSON object")
    return payload


def bearer_ok(header: str | None, token: str) -> bool:
    if header is None or not header.startswith("Bearer "):
        return False
    presented = header.removeprefix("Bearer ")
    if len(presented) != len(token):
        return False
    return secrets.compare_digest(presented, token)


def container_payload(spec: ContainerSpec) -> dict[str, Any]:
    return {
        "Id": spec.container_id,
        "Name": f"/{spec.name}",
        "Names": [f"/{spec.name}"],
        "Image": spec.image,
        "State": {"Running": True, "Status": "running"},
        "Status": "running",
        "Config": {"Image": spec.image, "Tty": False, "Labels": {}},
    }


def log_frame(line: str) -> bytes:
    payload = f"{line}\n".encode()
    header = struct.pack(">BxxxL", 1, len(payload))
    return header + payload


def write_chunk(handler: BaseHTTPRequestHandler, data: bytes) -> None:
    handler.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
    handler.wfile.write(data)
    handler.wfile.write(b"\r\n")
    handler.wfile.flush()


def begin_chunked(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "application/vnd.docker.raw-stream")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    handler.wfile.flush()


def end_chunked(handler: BaseHTTPRequestHandler) -> None:
    handler.wfile.write(b"0\r\n\r\n")
    handler.wfile.flush()


def unversioned(path: str) -> str:
    parts = path.split("/")
    if len(parts) > 1 and parts[1].startswith("v1."):
        return "/" + "/".join(parts[2:])
    return path


class DockerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, DockerServer):
            raise VerifyFailure("docker handler is bound to the wrong server")
        state = server.state
        route = unversioned(urlsplit(self.path).path)
        if route == "/_ping":
            body = b"OK"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if route == "/version":
            write_json(
                self,
                200,
                {"ApiVersion": API_VERSION, "Version": "27.0.0", "Os": "linux"},
            )
            return
        if route == "/containers/json":
            write_json(
                self,
                200,
                [container_payload(spec) for spec in state.containers.values()],
            )
            return
        parts = [part for part in route.split("/") if part]
        if len(parts) == 3 and parts[0] == "containers" and parts[2] == "json":
            spec = state.containers.get(parts[1])
            if spec is None:
                write_json(self, 404, {"message": "no such container"})
                return
            write_json(self, 200, container_payload(spec))
            return
        if len(parts) == 3 and parts[0] == "containers" and parts[2] == "logs":
            spec = state.containers.get(parts[1])
            if spec is None:
                write_json(self, 404, {"message": "no such container"})
                return
            spec.log_requests += 1
            self.stream_logs(state, spec)
            return
        if route == "/events":
            self.stream_events(state)
            return
        state.unknown_paths.append(route)
        write_json(self, 404, {"message": "unknown docker route"})

    def stream_logs(self, state: DockerState, spec: ContainerSpec) -> None:
        begin_chunked(self)
        try:
            while not state.stop.is_set():
                try:
                    line = spec.lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                write_chunk(self, log_frame(line))
                spec.lines_sent += 1
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        finally:
            if not self.wfile.closed:
                end_chunked(self)

    def stream_events(self, state: DockerState) -> None:
        begin_chunked(self)
        try:
            while not state.stop.is_set():
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        finally:
            if not self.wfile.closed:
                end_chunked(self)

    def log_message(self, format: str, *args: Any) -> None:
        return


class BrokerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, BrokerServer):
            raise VerifyFailure("broker handler is bound to the wrong server")
        state = server.state
        route = urlsplit(self.path).path
        if route != "/v1/notify/joe":
            with state.lock:
                state.unknown_paths.append(route)
            write_json(self, 404, {"message": "unknown broker route"})
            return
        if not bearer_ok(self.headers.get("Authorization"), state.token):
            with state.lock:
                state.wrong_auth += 1
            write_json(self, 401, {"message": "unauthorized"})
            return
        payload = read_json(self)
        titles: list[str] = []
        scopes: list[str] = []
        query_has_token = False
        fragment_tokens = 0
        buttons = payload.get("buttons")
        if isinstance(buttons, list):
            for button in buttons:
                if not isinstance(button, dict):
                    continue
                title = button.get("title")
                if isinstance(title, str):
                    titles.append(title)
                uri = button.get("uri")
                if isinstance(uri, str):
                    parsed = urlsplit(uri)
                    scope = parse_qs(parsed.query).get("scope", [""])[0]
                    scopes.append(scope)
                    if "token" in parse_qs(parsed.query):
                        query_has_token = True
                    fragment = parsed.fragment
                    if fragment.startswith("token=") and len(fragment) > len("token="):
                        fragment_tokens += 1
        call = NotifyCall(
            title=str(payload.get("title") or ""),
            message=str(payload.get("message") or ""),
            button_titles=titles,
            button_scopes=scopes,
            button_query_has_token=query_has_token,
            button_fragment_tokens=fragment_tokens,
        )
        with state.lock:
            state.calls.append(call)
        write_json(self, 200, {"ok": True})

    def log_message(self, format: str, *args: Any) -> None:
        return


class IncidentHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, IncidentServer):
            raise VerifyFailure("incident handler is bound to the wrong server")
        state = server.state
        route = urlsplit(self.path).path
        if route != "/v1/incidents":
            with state.lock:
                state.unknown_paths.append(route)
            write_json(self, 404, {"message": "unknown incident route"})
            return
        if not bearer_ok(self.headers.get("Authorization"), state.token):
            with state.lock:
                state.wrong_auth += 1
            write_json(self, 401, {"message": "unauthorized"})
            return
        payload = read_json(self)
        incident = payload.get("incident")
        if not isinstance(incident, dict):
            write_json(self, 400, {"message": "incident object required"})
            return
        call = IncidentCall(
            container_name=str(incident.get("container_name") or ""),
            line=str(incident.get("line") or ""),
            severity=str(incident.get("severity") or ""),
        )
        with state.lock:
            state.calls.append(call)
        write_json(self, 200, {"ok": True})

    def log_message(self, format: str, *args: Any) -> None:
        return


def start_server(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, name=type(server).__name__, daemon=True)
    thread.start()
    return thread


def stop_server(server: ThreadingHTTPServer, thread: threading.Thread | None) -> None:
    state = getattr(server, "state", None)
    stop = getattr(state, "stop", None)
    if isinstance(stop, threading.Event):
        stop.set()
    server.shutdown()
    server.server_close()
    if thread is not None:
        thread.join(timeout=5)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    if not isinstance(port, int):
        raise VerifyFailure("could not reserve a service port")
    return port


class Run:
    def __init__(self) -> None:
        self.run_id = secrets.token_hex(8)
        self.evidence = Path(f"/tmp/verify-homelab-log-watcher/{self.run_id}/evidence.txt")
        self.transcript = Transcript(self.evidence)
        self.scratch = Path(tempfile.mkdtemp(prefix=f"hlw-{self.run_id}-"))
        self.functions_token = secrets.token_hex(16)
        self.action_token = secrets.token_hex(16)
        self.incident_token = secrets.token_hex(16)
        self.secrets = [self.functions_token, self.action_token, self.incident_token]
        self.plant = ContainerSpec(PLANT_ID, PLANT_NAME, PLANT_IMAGE)
        self.ignored = ContainerSpec(IGNORED_ID, IGNORED_NAME, IGNORED_IMAGE)
        self.plant.lines.put(ERROR_LINE)
        self.plant.lines.put(INFO_LINE)
        self.ignored.lines.put(IGNORED_LINE)
        self.docker_state = DockerState(
            containers={
                self.plant.container_id: self.plant,
                self.ignored.container_id: self.ignored,
            }
        )
        self.broker_state = BrokerState(token=self.functions_token)
        self.incident_state = IncidentState(token=self.incident_token)
        self.docker_server: DockerServer | None = None
        self.broker_server: BrokerServer | None = None
        self.incident_server: IncidentServer | None = None
        self.threads: list[threading.Thread] = []
        self.service_port = 0
        self.base_url = ""
        self.process: subprocess.Popen[bytes] | None = None
        self.log_path = self.scratch / "watcher.log"
        self.passed = False

    def launch(self) -> None:
        if not PYTHON.is_file():
            raise VerifyFailure(f"missing venv python at {PYTHON}")
        self.docker_server = DockerServer(self.docker_state)
        self.broker_server = BrokerServer(self.broker_state)
        self.incident_server = IncidentServer(self.incident_state)
        self.threads = [
            start_server(self.docker_server),
            start_server(self.broker_server),
            start_server(self.incident_server),
        ]
        self.service_port = free_port()
        self.base_url = f"http://127.0.0.1:{self.service_port}"
        docker_port = server_port(self.docker_server)
        broker_port = server_port(self.broker_server)
        incident_port = server_port(self.incident_server)
        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.scratch),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(ROOT),
            "DOCKER_HOST": f"tcp://127.0.0.1:{docker_port}",
            "HOMELAB_FUNCTIONS_URL": f"http://127.0.0.1:{broker_port}",
            "HOMELAB_FUNCTIONS_TOKEN": self.functions_token,
            "LOG_WATCHER_STATE_PATH": str(self.scratch / "state.json"),
            "LOG_WATCHER_IGNORED_CONTAINERS": IGNORED_NAME,
            "LOG_WATCHER_PUBLIC_URL": self.base_url,
            "LOG_WATCHER_ACTION_TOKEN": self.action_token,
            "LOG_WATCHER_INCIDENT_WEBHOOK_URL": f"http://127.0.0.1:{incident_port}/v1/incidents",
            "LOG_WATCHER_INCIDENT_WEBHOOK_TOKEN": self.incident_token,
            "LOG_WATCHER_PHONE_NOTIFICATIONS_ENABLED": "true",
            "SERVICE_HOST": "127.0.0.1",
            "SERVICE_PORT": str(self.service_port),
            "LOG_LEVEL": "INFO",
        }
        if not child_env["DOCKER_HOST"].startswith("tcp://127.0.0.1:"):
            raise VerifyFailure("docker host left the loopback fake")
        self.transcript.line(
            f"lifecycle start run_id={self.run_id} evidence={self.evidence} scratch={self.scratch}"
        )
        self.transcript.line(
            "command=./.venv/bin/python .cursor/skills/verify-homelab-log-watcher/verify.py"
        )
        log_handle = self.log_path.open("wb")
        self.process = subprocess.Popen(
            [str(PYTHON), "-m", "homelab_log_watcher"],
            cwd=self.scratch,
            env=child_env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.transcript.line(f"lifecycle launch pid={self.process.pid} url={self.base_url}")

    def process_exited(self) -> bool:
        return self.process is not None and self.process.poll() is not None

    def wait_for(self, predicate: Callable[[], bool], timeout: float, detail: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process_exited():
                raise VerifyFailure(f"watcher exited before {detail}")
            if predicate():
                return
            time.sleep(0.05)
        raise VerifyFailure(f"timed out waiting for {detail}")

    def fetch(self, path: str) -> tuple[int, str, str]:
        return self._open(urllib.request.Request(f"{self.base_url}{path}"))

    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        header_map = {"Content-Type": "application/json"}
        if headers:
            header_map.update(headers)
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=header_map,
            method="POST",
        )
        return self._open(request)

    def _open(self, request: urllib.request.Request) -> tuple[int, str, str]:
        try:
            with opener().open(request, timeout=2) as response:
                body = response.read().decode("utf-8")
                content_type = response.headers.get_content_type()
                return response.status, content_type, body
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, exc.headers.get_content_type(), body

    def doctor(self) -> None:
        def healthy() -> bool:
            try:
                status, content_type, body = self.fetch("/health")
            except (urllib.error.URLError, TimeoutError):
                return False
            return status == 200 and content_type == "application/json" and '"ok": true' in body

        self.wait_for(healthy, 20, "GET /health")
        if self.process is None or self.process.poll() is not None:
            raise VerifyFailure("doctor found the watcher dead")
        self.transcript.line(
            'doctor health status=ok body={"ok": true} '
            f"pid={self.process.pid} url={self.base_url}"
        )

    def check(self, name: str, ok: bool, detail: str) -> None:
        if not ok:
            raise VerifyFailure(f"check {name} FAIL {detail}")
        self.transcript.line(f"check {name} PASS {detail}")

    def drive(self) -> None:
        status, content_type, body = self.fetch("/health")
        health = json.loads(body)
        self.check(
            "health",
            status == 200 and content_type == "application/json" and health == {"ok": True},
            f"status={status}",
        )
        status, content_type, body = self.fetch("/docs")
        self.check(
            "docs",
            status == 200
            and content_type == "text/html"
            and "homelab-log-watcher" in body
            and "/health" in body
            and "/v1/suppress" in body,
            f"status={status} type={content_type}",
        )
        status, content_type, body = self.fetch("/openapi.json")
        schema = json.loads(body)
        self.check(
            "openapi",
            status == 200
            and content_type == "application/json"
            and schema.get("openapi") == "3.1.0"
            and schema["paths"]["/health"]["get"]["responses"]["200"]["description"]
            == "Service health",
            "openapi=3.1.0",
        )

        def first_alert_ready() -> bool:
            with self.broker_state.lock:
                notify_count = len(self.broker_state.calls)
            with self.incident_state.lock:
                incident_count = len(self.incident_state.calls)
            return notify_count >= 1 and incident_count >= 1 and self.plant.lines_sent >= 2

        self.wait_for(first_alert_ready, 20, "first ERROR line to notify and emit an incident")
        time.sleep(0.4)
        with self.broker_state.lock:
            calls = list(self.broker_state.calls)
        with self.incident_state.lock:
            incidents = list(self.incident_state.calls)
        call = calls[0]
        self.check(
            "phone-alert",
            len(calls) == 1
            and call.title == f"log watcher - {PLANT_NAME}"
            and ERROR_LINE in call.message
            and "Log level: ERROR" in call.message
            and call.button_titles == ["Snooze issue 24h", "Snooze service 12h", "Snooze all 12h"]
            and call.button_scopes == ["fingerprint", "container", "global"]
            and call.button_query_has_token is False
            and call.button_fragment_tokens == 3,
            f"title={call.title} buttons={','.join(call.button_titles)} query_token=absent",
        )
        self.check(
            "quiet-info",
            len(calls) == 1 and len(incidents) == 1 and INFO_LINE not in call.message,
            f"notify={len(calls)} incident={len(incidents)}",
        )
        self.check(
            "ignored-container",
            self.ignored.log_requests == 0
            and all(IGNORED_NAME not in item.title for item in calls),
            f"log_requests={self.ignored.log_requests}",
        )
        status, _content_type, body = self.post_json(
            "/v1/suppress?scope=global&minutes=720",
            {},
            headers={"Authorization": f"Bearer {self.action_token}"},
        )
        created = json.loads(body)
        suppression = created.get("suppression")
        self.check(
            "suppression",
            status == 200
            and created.get("ok") is True
            and isinstance(suppression, dict)
            and suppression.get("scope") == "global",
            f"status={status} scope=global",
        )
        self.plant.lines.put(SECOND_ERROR)

        def second_incident_ready() -> bool:
            with self.incident_state.lock:
                return len(self.incident_state.calls) >= 2

        self.wait_for(second_incident_ready, 20, "incident after global snooze")
        time.sleep(0.4)
        with self.broker_state.lock:
            calls = list(self.broker_state.calls)
        with self.incident_state.lock:
            incidents = list(self.incident_state.calls)
        self.check(
            "incident-after-snooze",
            len(calls) == 1
            and len(incidents) == 2
            and incidents[1].container_name == PLANT_NAME
            and incidents[1].line == SECOND_ERROR
            and incidents[1].severity == "ERROR",
            f"notify={len(calls)} incident={len(incidents)}",
        )
        state_path = self.scratch / "state.json"
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        suppressions = saved.get("suppressions")
        fingerprints = saved.get("fingerprints")
        self.check(
            "state-file",
            isinstance(suppressions, list)
            and any(
                isinstance(item, dict) and item.get("scope") == "global" for item in suppressions
            )
            and isinstance(fingerprints, dict)
            and len(fingerprints) >= 1,
            f"suppressions={len(suppressions) if isinstance(suppressions, list) else 0}",
        )
        self.passed = True

    def dump_log(self) -> None:
        if not self.log_path.is_file():
            return
        raw = self.log_path.read_text(encoding="utf-8", errors="replace")
        tail = "\n".join(redact(raw, self.secrets).splitlines()[-80:])
        self.transcript.line("watcher-log-tail-start")
        for line in tail.splitlines():
            self.transcript.line(line)
        self.transcript.line("watcher-log-tail-end")
        if self.docker_state.unknown_paths:
            self.transcript.line(f"docker-unknown={self.docker_state.unknown_paths}")
        if self.broker_state.unknown_paths or self.broker_state.wrong_auth:
            self.transcript.line(
                f"broker-unknown={self.broker_state.unknown_paths} "
                f"wrong_auth={self.broker_state.wrong_auth}"
            )
        if self.incident_state.unknown_paths or self.incident_state.wrong_auth:
            self.transcript.line(
                f"incident-unknown={self.incident_state.unknown_paths} "
                f"wrong_auth={self.incident_state.wrong_auth}"
            )

    def cleanup(self) -> None:
        if self.process is not None and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
            except ProcessLookupError:
                pass
        self.docker_state.stop.set()
        for server, thread in zip(
            (self.docker_server, self.broker_server, self.incident_server),
            self.threads,
            strict=False,
        ):
            if server is not None:
                stop_server(server, thread)
        scratch_removed = False
        if self.scratch.is_dir():
            for child in sorted(self.scratch.glob("*"), reverse=True):
                if child.is_file():
                    child.unlink()
            self.scratch.rmdir()
            scratch_removed = not self.scratch.exists()
        evidence_exists = self.evidence.is_file()
        self.transcript.line(
            f"lifecycle cleanup complete scratch_removed={str(scratch_removed).lower()}"
        )
        self.transcript.line(
            f"lifecycle evidence exists={str(evidence_exists).lower()} path={self.evidence}"
        )


def main() -> int:
    run = Run()

    def stop(_signum: int, _frame: object) -> None:
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stop)
    code = 1
    try:
        run.launch()
        run.doctor()
        run.drive()
        code = 0
    except VerifyFailure as exc:
        run.transcript.line(f"result FAIL {exc}")
        run.dump_log()
        code = 1
    run.cleanup()
    if code == 0 and run.evidence.is_file():
        run.transcript.line("result PASS")
        return 0
    if code == 0:
        run.transcript.line("result FAIL evidence missing after cleanup")
    return 1


if __name__ == "__main__":
    sys.exit(main())
