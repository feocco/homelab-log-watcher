# Suppression

Suppression lets a person snooze phone notifications without stopping incident
delivery. The rule is written to the state file.

## Sub-features

- `suppression` creates a global snooze from `GET /v1/suppress`.
- `incident-after-snooze` posts the next error as an incident and does not post a second phone notification.
- `state-file` shows the global rule and a fingerprint record.

## How to get to it (user POV)

- Choose `Snooze all 12h` on the phone notification. That opens `GET /v1/suppress` with `scope=global`.
- A later error line from another container, or the same container with a new line, does not ring the phone.
- The incident path still receives that later line.

## Driving it with verify.py

Preconditions:

- Checks `phone-alert` and `quiet-info` have passed in this same run.
- The action token for this run is the query parameter `token`. The helper does not print the token.

- **Snooze.** Open the global snooze URL. The helper sends `GET /v1/suppress?token=<generated>&scope=global&minutes=720`. Check `suppression` passes with status 200, `ok` true, and `scope` `global`.
- **Later error.** The Docker fake then streams `ERROR pump controller offline` on `plant-monitor`. Check `incident-after-snooze` passes with one phone notification and two incidents. The second incident line is `ERROR pump controller offline` and the severity is `ERROR`.
- **Saved rule.** Read the state file in the scratch directory. Check `state-file` passes when `suppressions` contains `scope` `global` and `fingerprints` has at least one entry.

## Gotchas

- A wrong or missing action token returns 401 and writes nothing. This recipe uses the token from this run.
- Snooze blocks the phone path. The incident POST still runs. Count both.
- The state file is deleted with the scratch directory during cleanup. The evidence file keeps the `state-file` line.
- `minutes=0` stores a rule with no expiry. This recipe uses `minutes=720`.
