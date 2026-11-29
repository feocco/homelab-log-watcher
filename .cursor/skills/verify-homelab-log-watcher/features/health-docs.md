# Health and docs

Health and docs let a caller see that the watcher is up, read the HTML
reference, and read the OpenAPI schema.

## Sub-features

- `health` returns `{"ok": true}`.
- `docs` returns the HTML reference.
- `openapi` returns the OpenAPI 3.1 schema.

## How to get to it (user POV)

- Open `GET /health`.
- Open `GET /docs`.
- Open `GET /openapi.json`.

## Driving it with verify.py

Preconditions:

- `doctor` has printed `status=ok` for this run.
- The base URL in the `lifecycle launch` line is `http://127.0.0.1:<port>`.

- **Health.** Open `/health`. The helper sends `GET /health`. Check `health` passes with status 200 and body `{"ok": true}`.
- **Docs.** Open `/docs`. The helper sends `GET /docs`. Check `docs` passes with `text/html` that contains `homelab-log-watcher`, `/health`, and `/v1/suppress`.
- **Schema.** Open `/openapi.json`. The helper sends `GET /openapi.json`. Check `openapi` passes with `openapi` `3.1.0` and the `/health` 200 description `Service health`.

## Gotchas

- `python -m homelab_log_watcher --once` exits after attach, so `/health` dies with the process. The helper omits `--once`.
- A TCP accept without `{"ok": true}` is not ready.
- Do not call these routes on a deployed host from this skill.
