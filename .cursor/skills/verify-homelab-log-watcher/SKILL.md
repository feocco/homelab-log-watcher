---
name: verify-homelab-log-watcher
description: >-
  Prove homelab-log-watcher by running python -m homelab_log_watcher against
  loopback fakes for Docker, phone notifications, and the incident webhook.
  Use when checking /health, /docs, /openapi.json, /v1/suppress, or a matching
  container log line from this checkout without real secrets, a Docker daemon,
  or a deploy.
---

# Verify homelab-log-watcher

This skill runs the real `python -m homelab_log_watcher` process from this
checkout. Docker, `POST /v1/notify/joe`, and the incident webhook are loopback
fakes. The helper does not deploy, does not read `.env`, and does not use
production tokens.

## Launch

From the repo root, `scripts/verify --job verify-skill` installs the package into a fresh venv and runs it. By hand, with `.venv` installed by `pip install -e ".[test]"`:

```bash
./.venv/bin/python .cursor/skills/verify-homelab-log-watcher/verify.py
```

That command is the launch. The helper binds `127.0.0.1` ports, creates a
scratch directory, and starts three fakes.

- A Docker Engine API fake. It lists `plant-monitor` and `homelab-log-watcher`,
  and streams log frames for any container the process actually attaches to.
- A broker fake for `POST /v1/notify/joe`.
- An incident fake for `POST /v1/incidents`.

It then starts `-m homelab_log_watcher` under the interpreter that runs `verify.py`, with generated
tokens, `DOCKER_HOST=tcp://127.0.0.1:<port>`, and `SERVICE_HOST=127.0.0.1`.
The child environment lists only `PATH`, `HOME`, `LANG`, `PYTHONPATH`, the
loopback URLs, and the generated tokens.

Ready means stdout contains `doctor health status=ok` and `body={"ok": true}`.
`GET /health` must return `{"ok": true}`.

Each run owns a new scratch directory, new ports, and new tokens. Parallel
runs do not share state files or fakes. Do not point this helper at a deployed
host. Do not drive a process you did not start.

## Doctor

There is no long-lived verify instance to attach to. If anything looks off,
run the same command again. After launch, the helper probes `GET /health` on
the child it started and prints a `doctor` line with the pid and the loopback
URL. Refuse to drive when that line is missing, the pid is dead, or the body
is not `{"ok": true}`.

## Drive

The helper then runs these checks. Stdout prints `check <name> PASS` or the
process exits before a later check when one fails.

| Check | Expected observable |
| --- | --- |
| `health` | `GET /health` returns 200 `{"ok": true}` |
| `docs` | `GET /docs` returns 200 HTML that names `homelab-log-watcher`, `/health`, and `/v1/suppress` |
| `openapi` | `GET /openapi.json` returns 200 with `openapi` `3.1.0` and the `/health` 200 description `Service health` |
| `phone-alert` | The broker fake records one `POST /v1/notify/joe` titled `log watcher - plant-monitor` for `ERROR soil sensor failed`, with the three snooze buttons |
| `quiet-info` | The following `INFO watcher heartbeat ok` frame does not add a notification or an incident |
| `ignored-container` | The fake records zero log requests for the container named `homelab-log-watcher` |
| `suppression` | `POST /v1/suppress?scope=global` with the action token in the `Authorization` header returns 200 `{"ok": true}` |
| `incident-after-snooze` | A later `ERROR pump controller offline` line posts a second incident and does not post a second phone notification |
| `state-file` | The state file contains a global suppression and at least one fingerprint |

Feature recipes live in [`features/README.md`](features/README.md). Use the
feature file for the path you are proving. The helper runs every check in one
process so cleanup stays with the same owner.

Stable handles are the route paths and the `check <name>` lines.

## Evidence

The helper writes a transcript to
`/tmp/verify-homelab-log-watcher/<run_id>/evidence.txt` and prints that path
on `lifecycle start` and `lifecycle evidence`. The transcript records launch,
doctor, each check, cleanup, and `result PASS` or `result FAIL`. It does not
print token values. Button URIs are reduced to their `scope` values before
they are stored.

Proof standards:

- Exercise `python -m homelab_log_watcher` and the real HTTP routes. Do not
  call `AlertProcessor.process` or another in-process setter.
- Capture the action and the result. For a log line, keep both the broker
  notification and the incident POST. For snooze, keep both the `/v1/suppress`
  response and the following incident.
- Fakes replace only the production boundaries this process already calls.
  Those boundaries are the Docker Engine API, `HOMELAB_FUNCTIONS_URL`, and
  `LOG_WATCHER_INCIDENT_WEBHOOK_URL`. The helper must not contact a
  non-loopback address.
- After cleanup, the evidence file must still exist at the printed path.

## Cleanup

Cleanup always runs after success or failure. It sends `SIGTERM`, then
`SIGKILL` if needed, only to the process group of the watcher child. It does
not kill by process name. It stops the three fake servers, deletes the scratch
directory, and leaves the evidence file in place. Stdout must include
`lifecycle cleanup complete scratch_removed=true` and
`lifecycle evidence exists=true`.

If the helper itself is killed with `SIGKILL`, this process cannot run
cleanup. Read the evidence file for that `run_id`. The `scratch=` field is
that run's scratch directory. The `lifecycle launch` line names the child pid.
When the pid is still alive and its cwd is that scratch directory, send
`SIGTERM` to that process group, then delete only that scratch directory. Do
not kill by process name. A later run starts clean because it picks new ports
and a new scratch directory.

## Helpers

`verify.py` is executable. Invoke it with the repo venv from the repo root:

```bash
./.venv/bin/python .cursor/skills/verify-homelab-log-watcher/verify.py
```

It accepts no flags. Launch, doctor, drive, evidence, and cleanup are phases
of that process. They show up as `lifecycle`, `doctor`, `check`, and `result`
lines.

Each run is isolated. The helper never reads `.env`. It builds a child
environment with generated tokens and loopback URLs. `PYTHONPATH` is this
checkout's repo root. `SERVICE_HOST` is `127.0.0.1`. The HTTP client does not
use proxy environment variables. Child cwd is the scratch directory. Exit
status is 0 only when every check passed and the evidence file still exists
after cleanup.

GitHub Actions job `verify` in `.github/workflows/tests.yml` runs this command
on pull requests and on pushes to `main`. The job needs no secrets and no
hardware.

When the app changes, run `/maintain-verification-skill` so this map stays
honest.
