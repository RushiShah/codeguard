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
- `GITHUB_TOKEN`: only needed for GitHub imports and the PR review worker.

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

## PR review (Plan 2A)

Plan 2A adds pull request **intake**: a background worker polls GitHub for open pull requests
of projects that opted in, records each head commit as a revision, stores the changed files,
patches and changed line ranges, and takes a full snapshot of the head commit (reusing the
Plan 1 snapshot and stack detection). There is no analysis, no AI and no comment posting yet.

**Enable review on a project** (GitHub projects only):

```bash
curl -s -X PATCH http://127.0.0.1:8000/projects/$PID \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"review_enabled": true}'
```

**Token.** Set `GITHUB_TOKEN` in `.env`. A fine-grained personal access token needs the
repository permissions `pull requests: read` and `contents: read` on the repositories you
review.

**Run the worker** from `backend/` with `python -m app.worker`, in addition to the API. It
exits with an error if `GITHUB_TOKEN` is unset. `start.ps1` starts it for you when
`GITHUB_TOKEN` is set in `backend/.env` (output goes to the git-ignored `backend/worker.log`)
and stops it when the API stops; without a token it prints one message and runs the API only.
`POST /projects/{id}/poll` queues an immediate poll.

**What is stored:** pull requests; one revision per head commit (a force-push adds a revision,
older ones are kept); changed files with status, additions/deletions, previous path for
renames and the patch; the changed head-side line ranges per file (the whole file when GitHub
gives no patch); and a head-commit snapshot per revision.

| Method | Path | Notes |
| --- | --- | --- |
| PATCH | `/projects/{id}` | `{"review_enabled": bool}`; github projects only |
| POST | `/projects/{id}/poll` | 202 `{"queued": bool}`; 409 if review is off |
| GET | `/projects/{id}/pulls` | newest first, with the latest revision status |
| GET | `/pulls/{id}` | pull request with its revisions |
| GET | `/revisions/{id}/files` | `?include_patch=true` adds the patch text |

**Known limits**

- Polling interval is 120 s by default (`POLL_INTERVAL_SECONDS`).
- Draft pull requests are not ingested (they are listed, without a revision).
- At most 500 changed files (`MAX_PR_FILES`) and 200 KB per patch (`MAX_PATCH_BYTES`); beyond
  that the revision is marked `patches_truncated` and the patch is dropped (whole-file range).
- Fork pull requests: the head snapshot is fetched as the tarball of the **base** repository
  at the head SHA, which assumes GitHub serves fork commits that way. This is unverified until
  tried with a real token; the fallback `refs/pull/<n>/head` is not implemented.
- No analysis, AI review or comment posting yet (Plans 2B-2D and 3).
- On Windows the worker only shuts down gracefully on Ctrl+C. `start.ps1` stops it with
  `taskkill /PID <id> /T /F` (the whole process tree), which kills it; that is acceptable
  because interrupted jobs are recovered through the stale-lock path. Closing the console
  window instead of pressing Ctrl+C leaves the hidden worker running: stop it manually. The
  next `start.ps1` would start a second worker, which is safe because of job dedupe, but both
  write to `worker.log`.
- A failed revision (token missing `contents: read`, rate-limit retries exhausted, or
  `superseded: head moved`) is not retried automatically: the poller only creates revisions
  for new head SHAs, so the pull request has no usable revision until the next push. A manual
  retry endpoint is planned.
- Storage: every non-draft pull request head commit stores a full snapshot copy (up to
  `MAX_ZIP_BYTES` = 200 MB each) plus its patches in Postgres, with no retention yet. Enabling
  review on a repository with many open pull requests immediately stores one snapshot per pull
  request. PR snapshots (`source_ref` starting with `pr:`) appear in
  `GET /projects/{id}/snapshots`.
- A hard kill in the middle of an ingest can leave an orphaned snapshot directory in the store.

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
