# Quiet lines

Quiet lines keep an info line, and any line from the watcher container itself,
from becoming a phone notification or an incident.

## Sub-features

- `quiet-info` ignores `INFO watcher heartbeat ok`.
- `ignored-container` does not read logs from the container named `homelab-log-watcher`.

## How to get to it (user POV)

- A watched container writes an info line.
- The watcher container writes an error line.
- No extra phone notification arrives for either line.

## Driving it with verify.py

Preconditions:

- Check `phone-alert` has already passed in this same run.
- The Docker fake queues `INFO watcher heartbeat ok` on `plant-monitor` immediately after the error line.
- The Docker fake also queues `ERROR ignored container should stay quiet` on the container named `homelab-log-watcher`.

- **Info line.** The stream sends `INFO watcher heartbeat ok`. Check `quiet-info` passes with one notification and one incident, and the notification message does not contain that info line.
- **Ignored container.** The helper reads the fake's log-request count for `homelab-log-watcher`. Check `ignored-container` passes when that count is 0 and no notification title names that container.

## Gotchas

- The default ignore list is the container name `homelab-log-watcher`. A different name is watched.
- An info line that also contains `ERROR` is a match. The queued info line does not contain a match word.
- Do not treat a missing notification as proof if the watcher process has already exited. The `doctor` pid must still be the child this run started.
