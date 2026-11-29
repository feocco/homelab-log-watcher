# homelab-log-watcher verification map

This directory is the maintained source for verifying the user-facing behavior
of homelab-log-watcher. Read the index before driving the app, then use the
matching feature file as the recipe.

## Baseline preconditions

- Install `.venv` with `pip install -e ".[test]"` from the repo root.
- Run `./.venv/bin/python .cursor/skills/verify-homelab-log-watcher/verify.py`.
- The helper starts `python -m homelab_log_watcher` on `127.0.0.1` with an
  empty state file.
- Docker is the loopback Engine API fake. Phone delivery is the loopback
  `POST /v1/notify/joe` fake. Incidents are the loopback `POST /v1/incidents`
  fake.
- Require the `doctor` line to name `status=ok` and `body={"ok": true}`.
- Never drive an instance that was not started by this verification run.

## Driving conventions

- Start every recipe from the baseline command. The helper runs every check.
- Treat every command as literal.
- Run the process through `verify.py`. Do not call watcher functions directly.
- Do not remove proof artifacts during cleanup.

## Proof and skip reporting

- Capture the user action and the resulting state.
- HTTP proof includes the status and the response body field named in the check.
- Notification proof includes the broker title, the log line inside the message,
  and the snooze button titles.
- Mutation proof includes a read of the state file after the response returns.
- Record the feature ID and the check name with every artifact.
- Report an unreachable path with the attempted command and the unmet precondition.
- Do not report a skipped entry point as verified through a different path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the
user-visible behavior. It then uses exactly four H2 sections in this order.

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with verify.py` starts with `Preconditions:` and uses labeled
   bullets that pair each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

Keep implementation details out of the map. Name only user paths, stable
handles, required state, commands, and observable proof.

## Features

- [Health and docs](./health-docs.md) covers `/health`, `/docs`, and `/openapi.json`.
- [Phone alert](./phone-alert.md) covers one matching log line and the snooze buttons.
- [Quiet lines](./quiet-lines.md) covers an info line and the ignored watcher container.
- [Suppression](./suppression.md) covers a global snooze, the saved rule, and a later incident.
