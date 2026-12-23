# Agent notes

homelab-log-watcher tails Docker container stdout/stderr, matches warning and error lines, phones Joe through `homelab.notify_joe(...)`, and can POST a structured incident to a separate SRE webhook. Phone alerts and incidents have separate cooldowns.

## Layout

- `homelab_log_watcher/` — service source. `config.py` reads env. `watcher.py` attaches to Docker logs. `server.py` serves HTTP on port 8093 (`/health`, `/docs`, `/openapi.json`, `/v1/suppress`). `__main__.py` starts the server and the watcher.
- `tests/` — pytest files, including `tests/test_ci_workflows.py`.
- `scripts/` — `scripts/verify`, `scripts/verify-venv.sh`, `scripts/cursor-vm-setup`, `scripts/check-pr-evidence`, `scripts/install-hooks`.
- `.github/workflows/` — `tests.yml`, `container.yml`, `eng-gates-hooks.yml`.
- `.cursor/skills/verify-homelab-log-watcher/` — verify skill and `verify.py`.

CI uses Python 3.12. The package requires Python >= 3.11. Do not put secrets in code, commits, or pull requests. `.env.example` holds placeholders only.

## Setup

From the repo root, one command installs `.[test,lint]` into a venv and runs the same jobs as CI:

```bash
scripts/verify
```

`scripts/verify --list` prints `test`, `lint`, and `verify-skill`. On a Cursor cloud VM, `.cursor/environment.json` runs `bash scripts/cursor-vm-setup` first so `python3 -m venv` can work. If that is skipped, `scripts/verify` still creates the venv through `scripts/verify-venv.sh`.

Locally, `scripts/verify` uses a cache venv under `~/.cache/eng-gates/venv/`. In GitHub Actions it uses `.venv`.

## Test, lint, and type

These are the exact `run:` commands in `.github/workflows/tests.yml`. `.github/workflows/container.yml` also runs `scripts/verify --job test` on pull requests and on pushes to `main`.

Test:

```bash
scripts/verify --job test
```

That job runs `pytest -q -p no:cacheprovider`.

Lint and type:

```bash
scripts/verify --job lint
```

That job runs `ruff check .`, `ruff format --check .`, and `pyright --pythonpath` pointing at the job venv.

`.github/workflows/eng-gates-hooks.yml` runs `python3 .cursor/hooks/check-hook-pin`.

## Verify skill

Read `.cursor/skills/verify-homelab-log-watcher/SKILL.md`. It starts `python -m homelab_log_watcher` against loopback fakes for Docker, phone notifications, and the incident webhook. No real secrets, Docker daemon, or deploy.

From the repo root:

```bash
scripts/verify --job verify-skill
```

That is the verify job in `.github/workflows/tests.yml`. The helper is `.cursor/skills/verify-homelab-log-watcher/verify.py`. Feature recipes are in `.cursor/skills/verify-homelab-log-watcher/features/README.md`.

## Pull requests

Open the pull request as a draft. Fill every charter field before marking it ready:

```text
Tier: normal | major (why)
Changelog: New|Improved|Fixed|Security|Removed: one line of change, intent, and benefit
## Security
## Blast radius
## Rollback
## Verification
```

`## Verification` needs real command output and at least one openable https link (commit or CI run). HTML comments do not count as section content. `scripts/check-pr-evidence --body-file` checks the body. Do not merge with `--admin` or bypass a ruleset.
