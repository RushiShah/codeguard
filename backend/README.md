# AI CodeGuard backend

## What Plan 1 delivers

Ingestion only: import a project's source as an immutable **snapshot**, either by uploading a
ZIP or by pulling a GitHub repository, and detect its stack (ecosystems and frameworks). There
is **no review and no AI** yet. Snapshots are stored on local disk, with metadata in Postgres.

## Prerequisites

- Python 3.12+ (3.13.9+ recommended, see Known limits)
- Docker (for Postgres)

## Setup

Run everything from `backend/`.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows (Git Bash): source .venv/Scripts/activate
pip install -e ".[dev]"              # runtime deps + pytest
docker compose -f ../docker-compose.yml up -d postgres   # Postgres on 127.0.0.1:5433
cp .env.example .env                 # then fill in the values below
alembic upgrade head
```

### `.env` keys

See `.env.example` for every key with comments. The ones you must set:

- `JWT_SECRET`: at least 32 random bytes (auth answers 503 otherwise):
  `python -c "import secrets;print(secrets.token_hex(32))"`
- `ADMIN_PASSWORD_HASH`: bcrypt hash of the admin password (max 72 bytes), generated with the
  project's own helper (run from `backend/`):
  `python -c "from app.auth import hash_password;print(hash_password('your-password'))"`
- `GITHUB_TOKEN`: only needed for GitHub imports.

Others: `DATABASE_URL`, `SNAPSHOT_DIR`, `MAX_ZIP_BYTES`, `MAX_ZIP_ENTRIES`, `POLL_INTERVAL_SECONDS` (default 120), `MAX_PR_FILES` (default 500),
`MAX_PATCH_BYTES` (default 200000), `ENABLE_DOCS`
(default false: no `/docs`, `/redoc`, `/openapi.json`) and `ALLOWED_HOSTS` (a JSON list, default
`["127.0.0.1", "localhost"]`; requests with any other `Host` header get 400).

## Run

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Run it from `backend/` (the `.env` file and the relative `snapshots/` directory are resolved
against the working directory). Bind to `127.0.0.1` only: login has no rate limiting and the
service is meant for a single local admin. Do not use `--host 0.0.0.0`. The Host-header check
(`ALLOWED_HOSTS`) additionally defends against DNS-rebinding attacks from web pages in your
browser.

## Test

```bash
python -W error -m pytest -q
```

Needs the Postgres container. The suite creates `codeguard_test` itself and rebuilds its
schema on every run. As a safety guard, the suite refuses to run if the test database name
(from `TEST_DATABASE_URL`) does not end in `_test`.

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | no auth |
| POST | `/auth/login` | `{"password": "..."}` returns `{"token": "..."}` |
| GET | `/auth/me` | bearer token |
| POST | `/projects` | `{"name", "source_type": "zip"\|"github", "github_repo"?, "privacy_mode"?}` |
| GET | `/projects`, `/projects/{id}` | |
| POST | `/projects/{id}/snapshots/zip` | multipart field `file`; zip projects only |
| POST | `/projects/{id}/snapshots/github` | optional `{"ref": "..."}`; github projects only |
| GET | `/projects/{id}/snapshots`, `/snapshots/{id}` | |

All endpoints except `/health` and `/auth/login` need `Authorization: Bearer <token>`.

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' -d '{"password":"your-password"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

PID=$(curl -s -X POST http://127.0.0.1:8000/projects \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"demo","source_type":"zip"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['id'])")

curl -s -X POST http://127.0.0.1:8000/projects/$PID/snapshots/zip \
  -H "Authorization: Bearer $TOKEN" -F file=@repo.zip
```

`stack.skipped_paths` in a snapshot lists the first 1000 skipped files with a reason (for
example `too_large`, `unsafe_path`, `path_collision`); `stack.skipped_count` is the true total.

## Known limits

- **Unportable names.** A ZIP containing a name with `:`, a Windows-reserved name (`CON`,
  `NUL`, ...) or a trailing dot/space is rejected as a whole (422). GitHub import instead skips
  such files and records them in `skipped_paths`.
- **Path length.** Snapshot paths are limited to 1024 characters (and 255 per segment). On
  Windows the store uses extended-length paths, so deep paths work under a normal snapshot root.
- **Path collisions.** If two names alias the same file on disk (for example Windows 8.3 short
  names such as `LONGFI~1.TXT`), the second is skipped and recorded as `path_collision`.
- **`privacy_mode`** is stored but **not enforced** until phase 2 (nothing is sent to an AI yet).
- **No retention.** Snapshots are never deleted; there is no retention policy yet.
- **Write-once, not write-protected.** The store never overwrites a file, but snapshot files
  are ordinary files on disk and are not made read-only.
- **No login rate limiting.** Acceptable only because the server is bound to localhost.
- **Dev credentials.** The Postgres password in `docker-compose.yml` is for local dev only.
- **Python.** Upgrade to 3.13.9 or newer: 3.13.7 predates a `zipfile` security fix. The design
  does not depend on that fix.
- **Docker ports.** Postgres is on `127.0.0.1:5433` and Redis on `127.0.0.1:6380`.
