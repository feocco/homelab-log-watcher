# Phone alert

Phone alert sends Joe one notification when a container log line matches a
warning or error pattern, and includes three snooze buttons when the public
URL and action token are set.

## Sub-features

- `phone-alert` records one phone notification for `ERROR soil sensor failed`.
- `phone-buttons` includes the three snooze button titles and scopes.

## How to get to it (user POV)

- A running container writes an error line to stdout.
- The phone notification arrives with the container name, the log level, the line, and the snooze buttons.

## Driving it with verify.py

Preconditions:

- `doctor` has printed `status=ok` for this run.
- The Docker fake has already queued `ERROR soil sensor failed` on `plant-monitor`.
- `LOG_WATCHER_PUBLIC_URL` and `LOG_WATCHER_ACTION_TOKEN` are set inside the helper. The token is generated for this run.

- **Matching line.** The container writes `ERROR soil sensor failed`. The helper waits until the broker fake has one `POST /v1/notify/joe`. Check `phone-alert` passes.
- **Notification body.** The title is `log watcher - plant-monitor`. The message contains `Log level: ERROR` and `ERROR soil sensor failed`.
- **Buttons.** The button titles are `Snooze issue 24h`, `Snooze service 12h`, and `Snooze all 12h`. The scopes are `fingerprint`, `container`, and `global`. The query string has no `token` parameter. Each button URI has a `token` fragment.

## Gotchas

- `replace_me` is treated as an unset token. Buttons are omitted when the action token is unset. This run uses a generated token.
- The proof is the broker fake's recorded POST. Do not require a real Home Assistant notification.
- A second identical line inside the fingerprint cooldown does not send a second phone notification. This recipe uses one matching line.
