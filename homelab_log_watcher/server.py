from __future__ import annotations

import hmac
import json
import logging
import threading
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import Config
from .state import StateStore

LOGGER = logging.getLogger("homelab-log-watcher.server")

DOCS_HTML = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>homelab-log-watcher API</title>
    <style>
      :root { color-scheme: light dark; }
      body {
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        line-height: 1.5;
        margin: 2rem auto;
        max-width: 56rem;
        padding: 0 1rem 3rem;
      }
      code { font-family: "SFMono-Regular", Menlo, monospace; }
      h1, h2 { line-height: 1.2; }
      table { border-collapse: collapse; width: 100%; }
      th, td { border: 1px solid #9993; padding: 0.6rem; text-align: left; vertical-align: top; }
      th { font-weight: 600; }
    </style>
  </head>
  <body>
    <h1>homelab-log-watcher API</h1>
    <p>Small HTTP surface for service health, machine-readable API metadata, and manual suppression actions.</p>

    <h2>Endpoints</h2>
    <table>
      <thead>
        <tr><th>Method</th><th>Path</th><th>Purpose</th></tr>
      </thead>
      <tbody>
        <tr><td><code>GET</code></td><td><code>/health</code></td><td>Returns <code>{"ok": true}</code> when the server is reachable.</td></tr>
        <tr><td><code>GET</code></td><td><code>/docs</code></td><td>Returns this HTML reference.</td></tr>
        <tr><td><code>GET</code></td><td><code>/openapi.json</code></td><td>Returns the OpenAPI 3.1 schema for this service.</td></tr>
        <tr><td><code>POST</code></td><td><code>/v1/suppress</code></td><td>Creates a temporary suppression rule for phone alert actions.</td></tr>
      </tbody>
    </table>

    <h2>Suppression Actions</h2>
    <p><code>POST /v1/suppress</code> accepts the action token in the <code>Authorization: Bearer</code> header, the <code>X-Log-Watcher-Action-Token</code> header, or a JSON or form <code>token</code> field. A <code>token</code> query parameter is rejected. When <code>LOG_WATCHER_ACTION_TOKEN</code> is unset the endpoint returns <code>503</code>. When the token is missing or wrong it returns <code>401</code>.</p>
    <p><code>GET /v1/suppress</code> returns the phone snooze page. That page reads the token from the URL fragment and posts it. The fragment is not sent to the server on the GET.</p>
    <p>Supported <code>scope</code> values are <code>global</code>, <code>container</code>, <code>fingerprint</code>, and <code>pattern</code>. Scope fields may be query parameters or body fields:</p>
    <ul>
      <li><code>container</code>: requires <code>container</code></li>
      <li><code>fingerprint</code>: requires <code>fingerprint</code></li>
      <li><code>pattern</code>: requires <code>pattern</code></li>
    </ul>
    <p><code>minutes</code> is optional. Invalid values fall back to the configured mute default.</p>
    <p>See <code>/openapi.json</code> for the precise request and response schema.</p>
  </body>
</html>
"""

SUPPRESS_PAGE_HTML = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>Snooze log watcher</title>
  </head>
  <body>
    <p id="status">Sending snooze.</p>
    <script>
      const status = document.getElementById("status");
      const hash = window.location.hash.startsWith("#")
        ? window.location.hash.slice(1)
        : "";
      const fragment = new URLSearchParams(hash);
      const query = new URLSearchParams(window.location.search);
      const token = fragment.get("token") || "";
      if (window.history.replaceState) {
        const next = window.location.pathname + window.location.search;
        window.history.replaceState(null, "", next);
      }
      if (!token) {
        status.textContent = "Missing action token.";
      } else {
        const body = {token: token};
        for (const key of ["scope", "container", "fingerprint", "pattern", "minutes"]) {
          const value = query.get(key);
          if (value) {
            body[key] = value;
          }
        }
        fetch(window.location.pathname, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body),
        }).then(function (response) {
          status.textContent = response.ok ? "Snooze saved." : "Snooze failed.";
        }).catch(function () {
          status.textContent = "Snooze failed.";
        });
      }
    </script>
  </body>
</html>
"""

SUPPRESS_FIELD_PARAMETERS: list[dict[str, Any]] = [
    {
        "name": "scope",
        "in": "query",
        "required": False,
        "schema": {
            "type": "string",
            "enum": ["container", "fingerprint", "global", "pattern"],
        },
        "description": "Suppression scope. May also be sent in the POST body.",
    },
    {
        "name": "container",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
        "description": "Required when scope=container. May also be sent in the POST body.",
    },
    {
        "name": "fingerprint",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
        "description": "Required when scope=fingerprint. May also be sent in the POST body.",
    },
    {
        "name": "pattern",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
        "description": "Required when scope=pattern. May also be sent in the POST body.",
    },
    {
        "name": "minutes",
        "in": "query",
        "required": False,
        "schema": {"type": "integer", "minimum": 0},
        "description": "Optional duration. Invalid values fall back to the configured default.",
    },
]

OPENAPI_SCHEMA: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {
        "title": "homelab-log-watcher API",
        "version": "0.1.0",
        "description": (
            "HTTP endpoints exposed by homelab-log-watcher for health checks, "
            "service documentation, and manual suppression actions."
        ),
    },
    "paths": {
        "/health": {
            "get": {
                "summary": "Health check",
                "responses": {
                    "200": {
                        "description": "Service health",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"ok": {"type": "boolean", "const": True}},
                                    "required": ["ok"],
                                    "additionalProperties": False,
                                }
                            }
                        },
                    }
                },
            }
        },
        "/docs": {
            "get": {
                "summary": "Human-readable service documentation",
                "responses": {
                    "200": {
                        "description": "Service documentation",
                        "content": {"text/html": {"schema": {"type": "string"}}},
                    }
                },
            }
        },
        "/openapi.json": {
            "get": {
                "summary": "OpenAPI schema",
                "responses": {
                    "200": {
                        "description": "OpenAPI schema",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/v1/suppress": {
            "get": {
                "summary": "Open the phone snooze page",
                "description": (
                    "Returns HTML that posts the action token from the URL fragment. "
                    "A token query parameter is rejected and does not create a suppression."
                ),
                "parameters": SUPPRESS_FIELD_PARAMETERS,
                "responses": {
                    "200": {
                        "description": "Snooze page",
                        "content": {"text/html": {"schema": {"type": "string"}}},
                    },
                    "401": {
                        "description": "The token was sent in the query string",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    },
                    "503": {
                        "description": "Suppression actions are disabled because no action token is configured",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    },
                },
            },
            "post": {
                "summary": "Create a temporary suppression rule",
                "description": (
                    "Accepts the action token in the Authorization bearer header, "
                    "the X-Log-Watcher-Action-Token header, or the request body. "
                    "A token query parameter is rejected."
                ),
                "security": [{"BearerAuth": []}, {"ActionTokenHeader": []}],
                "parameters": SUPPRESS_FIELD_PARAMETERS,
                "requestBody": {
                    "required": False,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/SuppressionRequest"}
                        },
                        "application/x-www-form-urlencoded": {
                            "schema": {"$ref": "#/components/schemas/SuppressionRequest"}
                        },
                    },
                },
                "responses": {
                    "200": {
                        "description": "Suppression created",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SuppressionCreated"}
                            }
                        },
                    },
                    "400": {
                        "description": "Missing or invalid scope-specific parameters",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    },
                    "401": {
                        "description": "Missing or invalid action token, or token sent in the query string",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    },
                    "503": {
                        "description": "Suppression actions are disabled because no action token is configured",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    },
                },
            },
        },
    },
    "components": {
        "securitySchemes": {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "description": "Action token configured by LOG_WATCHER_ACTION_TOKEN.",
            },
            "ActionTokenHeader": {
                "type": "apiKey",
                "in": "header",
                "name": "X-Log-Watcher-Action-Token",
                "description": "Action token configured by LOG_WATCHER_ACTION_TOKEN.",
            },
        },
        "schemas": {
            "ErrorResponse": {
                "type": "object",
                "properties": {"error": {"type": "string"}},
                "required": ["error"],
                "additionalProperties": False,
            },
            "Suppression": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string"},
                    "container": {"type": "string"},
                    "fingerprint": {"type": "string"},
                    "pattern": {"type": "string"},
                    "expires_at": {"type": "string", "format": "date-time"},
                },
                "required": ["scope", "expires_at"],
                "additionalProperties": False,
            },
            "SuppressionRequest": {
                "type": "object",
                "properties": {
                    "token": {"type": "string"},
                    "scope": {
                        "type": "string",
                        "enum": ["container", "fingerprint", "global", "pattern"],
                    },
                    "container": {"type": "string"},
                    "fingerprint": {"type": "string"},
                    "pattern": {"type": "string"},
                    "minutes": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            "SuppressionCreated": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean", "const": True},
                    "suppression": {"$ref": "#/components/schemas/Suppression"},
                },
                "required": ["ok", "suppression"],
                "additionalProperties": False,
            },
        },
    },
}


class SuppressionServer:
    def __init__(self, *, config: Config, state: StateStore) -> None:
        self.config = config
        self.state = state
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(
            (self.config.service_host, self.config.service_port), handler
        )
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, name="suppression-server", daemon=True
        )
        self.thread.start()
        LOGGER.info(
            "Suppression server listening on %s:%s",
            self.config.service_host,
            self.config.service_port,
        )

    def _handler(self):
        config = self.config
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path == "/health":
                    write_json(self, HTTPStatus.OK, {"ok": True})
                    return
                if parsed.path == "/docs":
                    write_text(self, HTTPStatus.OK, DOCS_HTML, "text/html; charset=utf-8")
                    return
                if parsed.path == "/openapi.json":
                    write_json(self, HTTPStatus.OK, OPENAPI_SCHEMA)
                    return
                if parsed.path != "/v1/suppress":
                    write_json(self, HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                self._open_suppress_page(parsed.query)

            def do_POST(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path != "/v1/suppress":
                    write_json(self, HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                query = parse_qs(parsed.query)
                if query_token_rejected(self, query):
                    return
                if not config.action_token:
                    write_json(
                        self,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "suppression actions are disabled"},
                    )
                    return
                try:
                    body_fields, body_token = read_suppress_body(self)
                except ValueError:
                    write_json(self, HTTPStatus.BAD_REQUEST, {"error": "invalid body"})
                    return
                presented = presented_token(self, body_token)
                if presented is None or not hmac.compare_digest(presented, config.action_token):
                    write_json(self, HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return
                scope = field_value(query, body_fields, "scope")
                container = field_value(query, body_fields, "container")
                fingerprint_value = field_value(query, body_fields, "fingerprint")
                pattern = field_value(query, body_fields, "pattern")
                minutes = parse_minutes(
                    field_value(query, body_fields, "minutes"), config.mute_minutes
                )
                if scope == "container" and not container:
                    write_json(self, HTTPStatus.BAD_REQUEST, {"error": "container is required"})
                    return
                if scope == "fingerprint" and not fingerprint_value:
                    write_json(self, HTTPStatus.BAD_REQUEST, {"error": "fingerprint is required"})
                    return
                if scope == "pattern" and not pattern:
                    write_json(self, HTTPStatus.BAD_REQUEST, {"error": "pattern is required"})
                    return
                if scope not in {"container", "fingerprint", "global", "pattern"}:
                    write_json(self, HTTPStatus.BAD_REQUEST, {"error": "unsupported scope"})
                    return
                payload = state.add_suppression(
                    scope=scope,
                    now=datetime.now(UTC),
                    minutes=minutes,
                    container=container,
                    fingerprint_value=fingerprint_value,
                    pattern=pattern,
                )
                write_json(self, HTTPStatus.OK, {"ok": True, "suppression": payload})

            def _open_suppress_page(self, query_text: str) -> None:
                query = parse_qs(query_text)
                if query_token_rejected(self, query):
                    return
                if not config.action_token:
                    write_json(
                        self,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "suppression actions are disabled"},
                    )
                    return
                write_text(self, HTTPStatus.OK, SUPPRESS_PAGE_HTML, "text/html; charset=utf-8")

            def log_message(self, format: str, *args: Any) -> None:
                LOGGER.debug(format, *args)

        return Handler


MAX_SUPPRESS_BODY_BYTES = 65536
QUERY_TOKEN_ERROR = "token must be sent in a header or request body"
SUPPRESS_FIELDS = ("scope", "container", "fingerprint", "pattern", "minutes")


def query_token_rejected(handler: BaseHTTPRequestHandler, query: dict[str, list[str]]) -> bool:
    if "token" not in query:
        return False
    discard_request_body(handler)
    write_json(handler, HTTPStatus.UNAUTHORIZED, {"error": QUERY_TOKEN_ERROR})
    return True


def discard_request_body(handler: BaseHTTPRequestHandler) -> None:
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None or not raw_length.strip():
        return
    try:
        length = int(raw_length)
    except ValueError:
        return
    if 0 < length <= MAX_SUPPRESS_BODY_BYTES:
        handler.rfile.read(length)


def presented_token(handler: BaseHTTPRequestHandler, body_token: str | None) -> str | None:
    found: list[str] = []
    header = handler.headers.get("X-Log-Watcher-Action-Token")
    if header is not None and header.strip():
        found.append(header.strip())
    authorization = handler.headers.get("Authorization")
    if authorization is not None and authorization.strip():
        scheme, _, value = authorization.strip().partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            found.append(value.strip())
        else:
            found.append("")
    if body_token:
        found.append(body_token)
    if not found or any(item != found[0] for item in found):
        return None
    return found[0] or None


def read_suppress_body(handler: BaseHTTPRequestHandler) -> tuple[dict[str, str], str | None]:
    raw_length = handler.headers.get("Content-Length")
    if raw_length is None or not raw_length.strip():
        return {}, None
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise ValueError("invalid content length") from exc
    if length < 0 or length > MAX_SUPPRESS_BODY_BYTES:
        raise ValueError("invalid content length")
    if length == 0:
        return {}, None
    raw = handler.rfile.read(length)
    content_type = handler.headers.get_content_type()
    if content_type == "application/json":
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid json") from exc
        if not isinstance(payload, dict):
            raise ValueError("json object required")
        token = payload.get("token")
        token_text = token.strip() if isinstance(token, str) else None
        fields: dict[str, str] = {}
        for key in SUPPRESS_FIELDS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                fields[key] = value.strip()
            elif isinstance(value, int) and not isinstance(value, bool) and key == "minutes":
                fields[key] = str(value)
        return fields, token_text or None
    if content_type == "application/x-www-form-urlencoded":
        try:
            parsed = parse_qs(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ValueError("invalid form") from exc
        fields = {}
        for key in SUPPRESS_FIELDS:
            value = first(parsed, key)
            if value:
                fields[key] = value
        return fields, first(parsed, "token")
    raise ValueError("unsupported content type")


def field_value(query: dict[str, list[str]], body: dict[str, str], key: str) -> str | None:
    if body.get(key):
        return body[key]
    return first(query, key)


def first(params: dict[str, list[str]], key: str) -> str | None:
    values = params.get(key)
    if not values:
        return None
    value = values[0].strip()
    return value or None


def parse_minutes(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return max(0, parsed)


def write_json(
    handler: BaseHTTPRequestHandler, status: HTTPStatus, payload: dict[str, Any]
) -> None:
    body = json.dumps(payload).encode("utf-8")
    write_bytes(handler, status, body, "application/json")


def write_text(
    handler: BaseHTTPRequestHandler, status: HTTPStatus, payload: str, content_type: str
) -> None:
    write_bytes(handler, status, payload.encode("utf-8"), content_type)


def write_bytes(
    handler: BaseHTTPRequestHandler, status: HTTPStatus, body: bytes, content_type: str
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
