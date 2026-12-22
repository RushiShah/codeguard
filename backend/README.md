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
Plan 1 snapshot and stack detection). Plan 2A itself does no analysis; regression-risk
analysis is added by Plan 2B (see [Regression risk (Plan 2B)](#regression-risk-plan-2b)).
There is no AI and no comment posting yet.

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
- Regression-risk analysis arrives in Plan 2B (see
  [Regression risk (Plan 2B)](#regression-risk-plan-2b)); AI review arrives in Plans 2C-2D and
  comment posting in Plan 3A (see
  [Posting reviews to GitHub (Plan 3A)](#posting-reviews-to-github-plan-3a)).
- On Windows the worker only shuts down gracefully on Ctrl+C. `start.ps1` stops it with
  `taskkill /PID <id> /T /F` (the whole process tree), which kills it; that is acceptable
  because interrupted jobs are recovered through the stale-lock path (except a post job,
  which is marked `interrupted` instead of re-run; see
  [Posting reviews to GitHub (Plan 3A)](#posting-reviews-to-github-plan-3a)). Closing the console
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

## Regression risk (Plan 2B)

When a revision becomes `ready`, the worker queues an `analyze_revision` job. It parses the
head snapshot's code files (tree-sitter), finds the **changed symbols** (functions, methods,
classes; removed or renamed ones by comparing against the base version of each changed file,
fetched through the GitHub contents API), walks the **blast radius** (callers of those
symbols and their callers, two levels deep, and whether tests reference them), and assigns a **risk
level** of `low`, `medium`, `high` or `unknown` with plain-language reasons. Nothing is sent
to an AI.

The result is **evidence, not a guarantee**. The call graph is best-effort and
**name-matched**: a call to `helper` counts as a caller of every symbol named `helper`,
without import resolution. An impact is flagged `ambiguous` when the name is common (`get`,
`run`, `__init__`, ...), several symbols share it, or a removed name still exists elsewhere.

**Rules** (first match wins):

- `high`: a removed or signature-changed public symbol that still has a caller, or any changed
  symbol with at least `risk_high_callers` (10) callers. Ambiguous names never raise to high.
- `medium`: at least `risk_medium_callers` (3) callers and no test reaches it; a public
  signature change; a removed symbol with a caller; an ambiguous name with at least
  `risk_medium_callers` callers; or a changed migration file (`migrations/`,
  `alembic/versions/`, `database/migrations/`, `*.sql`).
- `unknown`: code files changed but none of them could be parsed, **or** the result would be
  `low` but the analysis is incomplete (see below).
- `low`: everything else (no code files changed, no changed functions or classes, no
  callers, or callers below thresholds), and only when the analysis is complete.

**Incomplete analysis.** Each of these is a gap, listed as its own reason:
the base version of a changed code file could not be fetched or parsed (deleted code can't be
detected; `stats.base_files_unavailable`); base files skipped by `MAX_BASE_FILES` or a rate
limit (`stats.base_files_skipped`); a changed code file not analyzed (size, file limit,
unreadable or parse error); a truncated PR file list or patch (`stats.pr_files_truncated`);
and renamed code files (importers of the old path are not checked). With any gap a would-be
`low` becomes `unknown`. `medium` and `high` stay as they are (they rest on positive
evidence) but still list the gaps, so a partial result says it is partial.

**Settings** (`.env`, upper case): `RISK_HIGH_CALLERS` (10), `RISK_MEDIUM_CALLERS` (3),
`MAX_INDEX_FILES` (20000 files parsed per snapshot), `MAX_INDEX_FILE_BYTES` (1 MB per file,
also the base-file size cap) and `MAX_BASE_FILES` (100 base files fetched per analysis).

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/revisions/{id}/analysis` | 404 `revision not found` or `no analysis yet` |

```json
{
  "revision_id": "b3b17772-3e65-41a6-b2be-c052cc9b6c21",
  "status": "ready",
  "risk_level": "high",
  "risk_reasons": [
    "removed public symbol helper (lib.py) has 1 caller",
    "call graph is name-matched and best-effort"
  ],
  "changed_symbols": [
    {"qualname": "helper", "name": "helper", "kind": "function", "path": "lib.py",
     "change": "removed", "is_public": true, "start_line": 1, "end_line": 2}
  ],
  "impacts": [
    {"symbol": {"qualname": "helper", "path": "lib.py", "change": "removed", "...": "..."},
     "callers": [{"path": "app.py", "line": 5, "caller": "run_app", "depth": 1,
                  "is_test": false}],
     "caller_count": 1, "tested": false, "ambiguous": false}
  ],
  "stats": {"files_indexed": 2, "files_skipped_size": 0, "files_skipped_limit": 0,
            "files_unreadable": 0, "parse_errors": 0, "base_files_fetched": 1,
            "base_files_skipped": 0, "base_files_unavailable": 0,
            "pr_files_truncated": false, "changed_symbols_total": 1, "impacts_total": 1},
  "created_at": "2026-11-23T12:38:17.285946Z"
}
```

**Known limits**

- Dart support depends on a less mature grammar; expect more missed symbols there.
- No framework awareness: Laravel routes, WordPress hooks, dependency injection, decorators
  and string-based registration are not seen as callers.
- Dynamic dispatch (method calls through a variable, reflection, `getattr`, callbacks) is
  invisible to name matching beyond the bare name.
- Analysis only re-runs when a revision is re-ingested; changes elsewhere in the repository do
  not refresh an existing analysis.
- Base files are fetched for at most `MAX_BASE_FILES` changed files; beyond that, removed
  symbols in the remaining files are not detected (`stats.base_files_skipped`). A base file
  that cannot be fetched falls back to the changed line ranges
  (`stats.base_files_unavailable`); either gap turns a would-be `low` into `unknown`. A
  GitHub authentication error instead fails the analysis job (no analysis is stored).
- `tested` is name-matched too: a test that calls an unrelated function with the same name
  counts, and then suppresses the "untested" `medium`.
- Only functions, methods and classes are tracked. Edits to top-level code, constants,
  class fields or imports produce no changed symbol (the reason says so).
- `pr_files_truncated` is set when the PR file list was cut at `MAX_PR_FILES` (or GitHub's
  cap), a file entry was dropped, or a patch was too big to store; it cannot tell these apart,
  so all of them count as a gap.
- A permanently failed analysis job (for example a final authentication error, or retries
  exhausted) stores no analysis row, so the API keeps answering `no analysis yet`.
- Changed files are indexed first, so the `MAX_INDEX_FILES` limit skips unchanged files
  before changed ones; callers in skipped files are still missed.
- An analysis job queued before review was turned off for the project does nothing.
- Each analysis re-parses the whole head snapshot, so cost grows with repository size. The
  worker logs the duration, files indexed and bytes read for each analysis.

## Deterministic tools (Plan 2C)

When a revision becomes `ready`, the worker also queues a `run_tools` job (next to
`analyze_revision`). It runs three pinned open-source tools over the head snapshot, each in
its own throw-away Docker container, and stores what they report as **findings**. The job
uses no GitHub API and nothing is sent to an AI.

| Tool | Checks |
| --- | --- |
| semgrep | our rule pack in `rules/semgrep/` (Python, JavaScript, PHP): `eval`/`exec`, shell commands, SQL built from strings or request data, unsafe YAML/pickle/`unserialize`, `innerHTML`, `child_process` |
| gitleaks | committed secrets (gitleaks' default rules, with our `rules/gitleaks.toml`) |
| ruff | Python syntax errors and likely runtime errors (`RUFF_SELECT`, default `E9,F63,F7,F82`) |

**First-time setup.** Docker Desktop must be running whenever the worker runs. Pull the
three images once (the worker never pulls; it runs with `--pull never`):

```bash
docker pull semgrep/semgrep:1.99.0
docker pull zricethezav/gitleaks:v8.21.2
docker pull ghcr.io/astral-sh/ruff:0.8.4
```

To change a version, set `SEMGREP_IMAGE`, `GITLEAKS_IMAGE` or `RUFF_IMAGE` in `.env` and pull
that tag. Other settings: `TOOLS_ENABLED` (JSON list, default
`["semgrep", "gitleaks", "ruff"]`), `TOOL_TIMEOUT_SECONDS` (180 per tool),
`TOOLS_TOTAL_BUDGET_SECONDS` (600; no new tool starts after that), `TOOL_MEMORY` (`1g`),
`TOOL_CPUS` (`1.0`), `TOOL_PIDS_LIMIT` (256), `TOOL_MAX_OUTPUT_BYTES` (20 MB),
`MAX_FINDINGS_PER_TOOL` (500), `DOCKER_BIN` (`docker`) and `RULES_DIR` (`rules`, relative to
`backend/`). `TOOLS_TOTAL_BUDGET_SECONDS + TOOL_TIMEOUT_SECONDS` plus about 100 s of
container teardown must stay below the 900 s job lease, or a slow run can be claimed a
second time. The worker refuses to start otherwise (unless `TOOLS_ENABLED` is `[]`).

**Sandbox.** The code under review is untrusted, so each container runs with
`--network none`, `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`,
`--user 65534:65534`, `--pids-limit`, `--memory`, `--cpus`, `--pull never` and a small
`noexec` `/tmp`. The snapshot is mounted read-only at `/src` and the rules read-only at
`/rules`. Output above the cap, a timeout or any abnormal exit kills and removes the
container. Only fixed error strings are stored, never tool stderr.

**The repository cannot switch the tools off.**

- All inline suppression comments are disabled, so a developer cannot silence a finding in
  the code under review: semgrep `nosemgrep` (`--disable-nosem`), gitleaks `gitleaks:allow`
  (`--ignore-gitleaks-allow`), ruff `noqa` (`--ignore-noqa`).
- Repository-side config is ignored: `.semgrepignore` (`--x-ignore-semgrepignore-files`),
  `.gitleaks.toml` (our `--config` wins), `.gitleaksignore` (masked with an empty file,
  whatever its letter case), `ruff.toml`/`.ruff.toml`/`pyproject.toml` (`--isolated`), and
  `.gitignore` for all three tools.
- `tests/` directories are scanned like any other code.

Recheck these flags whenever you bump an image version (a renamed flag would fail the run,
or silently re-enable a repository setting). `--x-ignore-semgrepignore-files` is
experimental and the most likely to change.

- semgrep: `--x-ignore-semgrepignore-files`, `--disable-nosem`, `--no-git-ignore`
- ruff: `--isolated`, `--ignore-noqa`, `--no-respect-gitignore`, `--force-exclude`
- gitleaks: `--ignore-gitleaks-allow`, `--gitleaks-ignore-path`

**Secrets.** gitleaks runs with `--redact`, and its snippets are stored redacted
(`***REDACTED***`). Any line that gitleaks flags is also replaced by
`***REDACTED (secret detected on this line)***` in the snippets of other tools' findings. The
gitleaks allowlist trades coverage for noise: files under `node_modules/`, `vendor/`,
`dist/` and `build/`, `*.min.js`, lock files (`package-lock.json`, `composer.lock`,
`yarn.lock`, `poetry.lock`) and files over about 2 MB are not scanned for secrets, so a secret
hidden there is missed.

**`in_diff`.** A finding is `in_diff: true` when its lines overlap the head-side lines that
the pull request changed (a file without a patch counts as changed throughout). The others
are in unchanged code. Both kinds are stored; the API shows only in-diff findings by default.
Findings are kept only for files in the snapshot and on lines that exist. A file flagged
binary (a NUL byte in its first 8 KB) is never read back: its findings keep the tool's own
snippet (often empty) and are not re-sliced or checked against its line count. Ruff findings
in notebooks (`.ipynb`) are dropped, because their lines do not map to the file.

**Failures** never fail the job. Each tool gets one `tool_runs` row whose `status` is
`ok`, `unavailable`, `timeout`, `failed` or `output_too_large`, with a fixed `error`. For
example, when Docker is not running or an image is missing:
`"docker or the tool image is not available: run docker pull zricethezav/gitleaks:v8.21.2"`.
Other errors include `tool timed out`, `tool exited with code 2`, `unparseable tool output`
and `time budget exhausted`. An `ok` run can still carry an `error` describing a partial
scan, with counts only: `"3 file(s) not fully scanned"` (semgrep could not parse a file or
hit its per-file timeout or memory limit), `"scan coverage unknown"`, or `"2 finding(s)
dropped (file unreadable)"`, joined with `; ` when several apply. Only unexpected errors
(for example a database error) fail the job, which is then retried.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/revisions/{id}/findings` | `?in_diff=true` (default), `false` or `all`; `severity=`; `tool=`; `limit` (1-500, default 200); `offset` |
| GET | `/revisions/{id}/tool-runs` | one row per tool, by tool name |

Both answer 404 `revision not found` for an unknown revision. They return empty lists while
the tools have not run yet. An empty `/findings` page does **not** mean the code is clean:
read `/tool-runs` with it, where tools that failed, were unavailable, timed out, never ran
or scanned only partly show up. Findings are ordered in-diff first, then by severity
(`critical`, `high`, `medium`, `low`, `info`), path and line. `total` counts every finding
that matches the filters. An unknown `severity` or `tool` gives 422.

```json
{
  "items": [
    {"id": "5f0c8f7e-2d1b-4c43-9a51-0c6f0f3a9d11", "tool": "semgrep",
     "rule_id": "codeguard.python.eval-exec", "severity": "high", "confidence": "medium",
     "source": "tool_confirmed",
     "title": "eval-exec",
     "description": "eval()/exec() is called on a value that is not a string literal.",
     "path": "vuln/py_eval.py", "start_line": 2, "end_line": 2,
     "snippet": "    return eval(expr)",
     "why": "Evaluating dynamic input runs arbitrary Python code ...",
     "suggested_fix": "Avoid eval/exec. Parse data with ast.literal_eval ...",
     "in_diff": true}
  ],
  "total": 1
}
```

```json
[
  {"tool": "gitleaks", "status": "unavailable", "duration_ms": 41, "findings_total": 0,
   "findings_stored": 0,
   "error": "docker or the tool image is not available: run docker pull zricethezav/gitleaks:v8.21.2"},
  {"tool": "ruff", "status": "ok", "duration_ms": 812, "findings_total": 1,
   "findings_stored": 1, "error": null},
  {"tool": "semgrep", "status": "ok", "duration_ms": 9450, "findings_total": 1,
   "findings_stored": 1, "error": null}
]
```

**Live tests (opt-in).** `tests/review/tools/test_live_tools.py` runs the real pinned images
through the real sandbox and `run_tools` over a deliberately flawed snapshot: findings
despite repository config and suppression comments, no raw secret stored, `in_diff`, a
missing image (`unavailable`), a timeout, no network, read-only mounts and no container left
behind. They are skipped by default. With Docker running and the three images pulled (above),
run them with `CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q
tests/review/tools/test_live_tools.py` (about a minute). Re-run them after any image bump.

**Adding a semgrep rule.** Add it to the right file in `rules/semgrep/` (`python.yml`,
`javascript.yml`, `php.yml`). Give it an id starting with `codeguard.` and `metadata`
`severity`, `confidence`, `why` and `fix`. Do not put other YAML or JSON files under `rules/`:
semgrep loads all of them. `tests/review/tools/test_rules.py` checks that the required rule
ids are each present exactly once, that the pack stays small, and that no other rule files
exist. Update its expectations when you add a rule.

**Owner standards in semgrep (Plan 3B).** A project's active, enabled executable standard
rules (organisation rules plus project overrides) run in the same semgrep container. For each
run the canonical rule files are rebuilt from the stored rule bodies, written to a fresh
directory under `STANDARDS_TMP_DIR` (default `standards-tmp`, relative to `backend/`; it must
not be inside the snapshot store), mounted read-only at `/standards` and deleted afterwards.
Findings get rule ids `standards.<key>`, the rule's title and severity. A stored rule that no
longer validates is skipped (logged with counts). A rule semgrep cannot load (for example a
pattern that is not valid code in its language) does not stop the scan: `tool_runs.error`
says `N standards rule(s) failed to load`. If the directory cannot be written, semgrep runs
without the standards and `tool_runs.error` says `standards rules not applied`. Set
`STANDARDS_ENABLED=false` to turn the whole feature off. Live check:
`CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q tests/standards/test_live_standards.py`.

**Known limits**

- No ESLint, PHPStan or `dart analyze` yet: they need the project's dependencies installed
  and network access, which the sandbox does not allow.
- The semgrep rule pack is small, our own, and pattern-based. Indirect data flows (a value
  passed through variables or other functions) are not caught.
- Results are facts reported by tools, not a verdict. A clean run does not mean the code is
  safe, and a finding can be a false positive.
- A permanently failed tools job (retries exhausted) stores no `tool_runs` rows, so it shows
  only as missing tool runs.
- Tools run only when a revision is ingested. Re-running them needs a new revision.
- While the containers run, the job keeps a read-only database transaction open (no row
  locks) for up to about 15 minutes.
- semgrep skips files over 1 MB (`--max-target-bytes 1000000`). semgrep 1.99 does not report
  those skips, so they do not appear in the `tool_runs` count. Files it reports as not fully
  scanned (parse errors, per-file timeout, memory) are counted in `tool_runs.error`.
- `node_modules/`, `vendor/`, `dist/` and `build/` are excluded by all three tools, and
  `*.min.js` by semgrep and gitleaks, `.git` by semgrep and ruff. Ruff's own default
  excludes also apply (`.venv`, `venv`, `site-packages`, `.tox`, `_build`, `buck-out`,
  `.git` and similar), so code placed there is not checked by ruff.
- Findings in binary-flagged files are kept without a snippet from the snapshot (see
  `in_diff` above).
- Files beyond GitHub's changed-files cap for a pull request have no changed lines recorded,
  so their findings get `in_diff: false` and the default filter hides them.
- On a Linux host the containers run as uid 65534. If the snapshot store is not
  world-readable (for example a `umask` of `077`), the tools cannot read the files and report
  them as clean. Keep `SNAPSHOT_DIR` and its files world-readable on such hosts.

## AI review and verdict (Plan 2D)

When a revision becomes `ready`, the worker also queues a `review_revision` job (next to
`analyze_revision` and `run_tools`, due 20 s later). It waits for the other two: while the
analysis row or a `tool_runs` row for an enabled tool (`TOOLS_ENABLED`, by name) is missing,
the job re-queues itself every 30 s, up to `REVIEW_WAIT_SECONDS` (900) after ingest. After
that it reviews anyway and marks the review `inputs_incomplete`. The job then:

1. computes the **recommendation** from the evidence (fixed rules below, never from the AI's
   prose), and
2. when the project allows it, makes **one** AI call to Claude through Anthropic's API that
   summarises the change, triages the in-diff tool findings, suggests extra "AI-suspected"
   findings and drafts a change request.

The review is always stored. If the AI is off, over budget or failing, you still get the
deterministic recommendation. The job uses no GitHub API, and nothing is posted to GitHub.

**What is sent to the AI** (and nothing else):

- our fixed system prompt (the reviewer instructions and the reply's JSON schema);
- a fixed one-line notice that everything inside the data markers is untrusted repository
  data, not instructions, and that a block ends only at the exact per-call end-marker line;
- the pull request title, author, and base/head branch names;
- the regression-risk level, its reasons and up to ten top impacts (symbol, change kind,
  path, caller count, tested flag);
- the in-diff tool findings (tool, rule, severity, location, title, redacted snippet);
- per changed file: path, status, `+additions -deletions` and its **redacted patch**. Each
  added and context line carries its line number in the new file (for example
  `  12 +    return total / count`), so the AI can cite exact lines. A file the pull request
  deletes (status `removed`) is listed as `path (removed): patch withheld`: its content is
  never sent.

**What is never sent:** whole files or any snapshot content beyond the patches, `.env` or
any other configuration of this service, the GitHub token, the Anthropic key, repository
name or URL, organization/project ids, findings outside the diff, and secrets that the
redaction below recognises. The text is cut to `AI_MAX_INPUT_CHARS` (120000), dropping
lower-priority patches first, then findings, then file lines.

**Redaction** (before anything leaves the machine):

- every line that a gitleaks finding of the revision covers (in the diff or not) is replaced
  by `***REDACTED (secret detected on this line)***` in patches and snippets;
- every line of a private key block (`BEGIN ... PRIVATE KEY` up to `END ... PRIVATE KEY`,
  or to the end of the patch) is replaced the same way, removed lines included. When a hunk
  starts inside a key (an `END ... PRIVATE KEY` line with no `BEGIN` in view), every line of
  that hunk up to the `END` line is replaced;
- removed (`-`) lines that look like a credential assignment (a name containing `password`,
  `passwd`, `pwd`, `secret`, `token`, `api_key`/`apikey`, `private_key`, `auth` or
  `credential`, then `:` or `=` and a value of 6 or more characters) are replaced the same
  way. gitleaks scans only the head snapshot, so removed lines never get its line numbers;
- hunk headers are sent as their line range only (`@@ -1,4 +1,5 @@`); the function-context
  text git adds after the second `@@` is dropped, and a malformed header is sent as `@@`;
- well-known token formats (AWS access keys, GitHub tokens, Anthropic keys, Slack tokens,
  Google API keys, private key headers) are replaced by
  `***REDACTED (secret-like token)***` everywhere, removed (`-`) patch lines included.

Known limits of redaction: a secret in a format gitleaks does not know (and not one of the
token formats above), or in a file excluded from gitleaks (see
[Deterministic tools](#deterministic-tools-plan-2c)), **can be sent**. The removed-line check
is a name pattern, not a scanner: a removed secret that is not written as such an assignment
(for example a bare token on its own line, or a connection URL with an embedded password)
can still be sent. If a repository must not leave the machine at all, use `tools_only`.

**`privacy_mode`** (per project, set on `POST /projects`): `full_ai` (default) allows the
AI call above. With `tools_only`, nothing leaves the machine: no context is built, the
provider is never created, and the review stores `ai_status: "skipped_privacy"` with the
deterministic recommendation only.

**Enable it.** Put your Anthropic API key in `backend/.env` as `ANTHROPIC_API_KEY=...`.
That file is git-ignored; the key is handed only to the Anthropic client, and is never
logged, printed or stored. Without a key the review records `ai_status: "unavailable"`
(`ai_error: "not_configured"`). Settings (`.env`, upper case):

| Setting | Default | Meaning |
| --- | --- | --- |
| `AI_PROVIDER` | `anthropic` | blank turns the AI off (`ai_status: "disabled"`) |
| `AI_MODEL` | `claude-opus-5-5` | e.g. `AI_MODEL=claude-sonnet-5-5` for a cheaper, faster model |
| `AI_EFFORT` | `high` | `low`, `medium`, `high`, `xhigh` or `max` |
| `AI_MAX_OUTPUT_TOKENS` | `16000` | cap on the model's thinking plus its reply |
| `AI_TIMEOUT_SECONDS` | `300` | per attempt |
| `AI_MAX_RETRIES` | `1` | SDK-level retries of a failed request |
| `AI_MAX_INPUT_CHARS` | `120000` | context size cap |
| `AI_MAX_AI_FINDINGS` | `15` | AI-suspected findings kept per review |
| `AI_MONTHLY_TOKEN_CAP` | `5000000` | input + output tokens per UTC month, all reviews |
| `REVIEW_WAIT_SECONDS` | `900` | how long a review waits for analysis and tools |

`AI_TIMEOUT_SECONDS * (AI_MAX_RETRIES + 1) + 60` must stay below the 900 s job lease
(default 660), or a slow call could be claimed a second time. The worker refuses to start
otherwise (unless `AI_PROVIDER` is blank). The request asks for structured JSON output and
opts in to Anthropic's server-side fallbacks, so a refused request can be answered by a
fallback model. `ai_model` then shows the model that actually answered. A refusal that is
not recovered is recorded as `ai_error: "refused"`.

**Recommendation** (`recommendation`, with plain `recommendation_reasons`). It comes only
from the tool-confirmed findings, the tool run coverage, the regression risk and the input
completeness. The AI can never lower it. Its only possible effect is upward and limited: an
AI-suspected `high` finding that passed validation can raise `no_blocking_issues_found` to
`review_carefully`. The AI can never cause `request_changes`:

- `request_changes`: a tool-confirmed `critical` or `high` finding on changed lines;
- `review_carefully`: otherwise, when the risk is not `low`, a `medium` tool finding is on
  changed lines, a tool did not complete cleanly or scanned only partly, the inputs were
  incomplete, or an AI-suspected `high` finding exists (reason
  `AI-suspected high-severity issue (unverified)`);
- `no_blocking_issues_found`: none of the above. Its reasons always end with "this is
  evidence from automated checks, not an approval".

This is **evidence, not approval**: no level means the change is safe to merge.

**AI triage and AI findings are advisory.** The AI's verdict on a tool finding
(`triage`: `confirmed`, `likely_false_positive` or `unsure`, with a `triage_note`) is shown
next to the finding. It never hides, removes or changes a tool finding. AI-suspected
findings (`source: "ai_suspected"`, `tool: "ai"`) are kept only when they are validated
against the diff: the path must be a changed file whose patch the AI saw, the lines must
overlap the changed lines, the quoted evidence must appear in the head file at those lines,
and no tool finding may already cover them. The dropped ones are counted in `stats`.

**AI text is untrusted.** `ai_summary`, `ai_change_request`, `triage_note` and every text
field of an AI-suspected finding are written by a model that read untrusted code. Escape
them when you display them; never render them as HTML or Markdown with links. The
`change_request` is a draft only: nothing is posted.

**Failures** never block the review. `ai_status` is `done`, `skipped_privacy`, `disabled`,
`budget_exceeded`, `unavailable` or `failed`, and `ai_error` is a fixed category (for
example `not_configured`, `empty_context`, `auth`, `rate_limited`, `unavailable`,
`rejected`, `refused`, `truncated`, `bad_output`), never error text. `unavailable` means the
API could not be reached or answered with an outage-type status (timeout, network, 5xx,
overloaded, and other statuses such as 402, 409 or 413). `rejected` means the API refused the
request itself (400, 404 or 422: for example a beta flag, the output schema or the model
name it does not accept); check `AI_MODEL` and run the live test. Every AI call writes one
`llm_usage` row (tokens, model, `ok`/`error`), and the monthly cap is checked against
those rows.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/revisions/{id}/review` | 404 `revision not found` or `no review yet` |
| GET | `/revisions/{id}/findings` | also `?source=tool_confirmed` or `ai_suspected` (422 otherwise); each item now has `triage` and `triage_note` |

```json
{
  "revision_id": "b3b17772-3e65-41a6-b2be-c052cc9b6c21",
  "recommendation": "review_carefully",
  "recommendation_reasons": [
    "ruff: 1 medium in changed lines", "regression risk: low",
    "gitleaks did not complete cleanly (unavailable)",
    "AI-suspected high-severity issue (unverified)"
  ],
  "risk_level": "low",
  "ai_status": "done", "ai_error": null, "ai_model": "claude-opus-5-5",
  "ai_summary": "Adds total() and show().",
  "ai_change_request": "Please guard the division in total() at app.py:3.",
  "inputs_incomplete": false, "input_tokens": 1500, "output_tokens": 250,
  "stats": {"files_included": 1, "findings_included": 1, "input_truncated": false,
            "dropped_outside_diff": 0, "...": "..."},
  "created_at": "2026-11-28T12:00:00Z",
  "counts": {
    "tool_in_diff": {"critical": 0, "high": 0, "medium": 1, "low": 0, "info": 0},
    "ai_suspected": {"critical": 0, "high": 1, "medium": 0, "low": 0, "info": 0}
  }
}
```

`counts.tool_in_diff` counts tool-confirmed findings on changed lines; `counts.ai_suspected`
counts the AI-suspected findings, by severity.

**Costs.** One call per review (plus a fallback attempt when the request is refused).
The input is bounded by `AI_MAX_INPUT_CHARS` (120000 characters, roughly 30000-40000
tokens) and the output by `AI_MAX_OUTPUT_TOKENS` (16000). On `claude-opus-5-5` this cap is
shared by the model's adaptive thinking (which cannot be turned off on that model) and the
reply, so a lower cap makes large reviews end as `truncated` while the tokens are still
billed. Small pull requests use far less. Look up the current per-token prices of your `AI_MODEL` on Anthropic's pricing page.
`AI_MONTHLY_TOKEN_CAP` stops AI calls for the rest of the UTC month once reached
(`budget_exceeded`). Token counts include every attempt reported in the reply's usage
iterations, so tokens spent on a refused attempt before a fallback are counted too. A
request that fails before a reply (timeout, network) is recorded with 0 tokens, although
Anthropic may still bill part of it.

**Live test (opt-in).** `tests/review/ai/test_live_ai.py` calls the real API with your key.
It is skipped by default. Run it with `CG_LIVE_AI=1 .venv/Scripts/python -W error -m pytest
-q tests/review/ai/test_live_ai.py`, with `ANTHROPIC_API_KEY` set in `backend/.env`. It
spends a small number of real tokens. The last test makes one real request with a
deliberately invalid key to check the 401 mapping: it needs network but no valid key, and runs
without `ANTHROPIC_API_KEY`.

**Known limits**

- No in-job retry of the AI call (beyond the SDK's `AI_MAX_RETRIES`): a failed call is
  recorded and the review is stored without AI output. Re-running needs a new revision.
- One AI call per review; a large pull request is cut to `AI_MAX_INPUT_CHARS`
  (`stats.input_truncated`), and dropped files are not reviewed by the AI.
- The AI sees patches only, not whole files, so it can miss issues that need more context.
- No coding standards or project rules are applied yet (Plan 3).
- The drafted change request is posted only after the owner edits and approves it (see
  [Posting reviews to GitHub (Plan 3A)](#posting-reviews-to-github-plan-3a)).
- Prompt injection in the code under review can still skew the AI's prose (summary, triage,
  suggested findings). It can never lower the recommendation or cause `request_changes`; at
  most an injected `high` AI finding that passes the diff validation raises it to
  `review_carefully`.
- A review job queued before review was turned off for the project does nothing.
- The review job keeps its lease and an open database transaction for up to about 11
  minutes during the AI call (`AI_TIMEOUT_SECONDS * (AI_MAX_RETRIES + 1)`). A
  deployment-side `idle_in_transaction_session_timeout` shorter than that kills the
  transaction: the job is retried and the AI is called (and paid for) a second time.
- The monthly token cap is checked without a lock, so reviews running at the same time can
  overshoot `AI_MONTHLY_TOKEN_CAP` slightly.
- The token usage of a call whose job transaction rolls back afterwards (for example a
  database error or a lost lease) is not recorded, so it does not count toward the cap.
- Only built-in tools (`semgrep`, `gitleaks`, `ruff`) are waited for. An unknown name in
  `TOOLS_ENABLED` is ignored by the tools job (a warning is logged) and by the review.

## Posting reviews to GitHub (Plan 3A)

Plan 3A lets you post a stored review to the pull request on GitHub, **only after you read
and approve the exact text**. Posting is a separate job (`post_review`) run by the worker,
under the identity of the `GITHUB_TOKEN` owner. Nothing is ever posted automatically.

**Switch it on.** GitHub posting stays OFF until `GITHUB_WRITE_ENABLED=true` is set in
`backend/.env` (git-ignored). The API and the worker both read it; the worker logs
`GitHub posting is ENABLED` once at start when it is on. The token then also needs the
fine-grained repository permission **`Pull requests: Read and write`** (in addition to
`contents: read`). Without it the job fails with `github: write permission missing`.
A fine-grained token cannot reach a repository owned by another *personal* account where
you are only a collaborator, and an organisation can block fine-grained tokens. In those
cases use a classic personal access token with the `repo` scope. Be aware that it reaches
every repository you can access, with full write access, so keep it out of anything but
`backend/.env`.

**Upgrading.** The inline comment format changed (the title now sits behind a
`**Title:**` label), so a post approved before that change fails with `preview changed`:
open the preview again and approve the new hash.

**Double lock.** A post needs both the setting and your approval of a preview hash. The hash
covers the summary text and the selected inline comments. Approve the preview you saw:
editing the draft or changing the selection requires a new preview and a new approval (the
approve call answers 409 `preview changed`, and the job checks the hash again before
writing anything).

**The flow** (`$RID` is a revision id from `GET /pulls/{id}`):

```bash
H="Authorization: Bearer $TOKEN"
# 1. The draft change request: your saved text, else the default built from the review.
curl -s -H "$H" http://127.0.0.1:8000/revisions/$RID/review/draft
# 2. Save your edited draft (plain text, at most 20000 characters).
curl -s -X PUT -H "$H" -H 'Content-Type: application/json' \
  -d '{"body":"Please guard the division in total()."}' \
  http://127.0.0.1:8000/revisions/$RID/review/draft
# 3. Preview exactly what would be posted, choosing inline findings by id (repeat inline=).
curl -s -H "$H" "http://127.0.0.1:8000/revisions/$RID/review/preview?inline=$F1&inline=$F2"
# 4. Approve that preview: same ids, the preview_hash it returned.
curl -s -X POST -H "$H" -H 'Content-Type: application/json' \
  -d "{\"preview_hash\":\"$HASH\",\"inline_finding_ids\":[\"$F1\",\"$F2\"]}" \
  http://127.0.0.1:8000/revisions/$RID/review/post
# 5. What was posted, and the last post job's outcome.
curl -s -H "$H" http://127.0.0.1:8000/revisions/$RID/review/posted
```

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/revisions/{id}/review/draft` | `{body, is_default, updated_at}` |
| PUT | `/revisions/{id}/review/draft` | `{"body": "..."}` |
| GET | `/revisions/{id}/review/preview` | `?inline=<finding id>` (up to 100); `{summary_body, inline, preview_hash, write_enabled, head_sha, warnings}` |
| POST | `/revisions/{id}/review/post` | `{"preview_hash", "inline_finding_ids"}` (up to 100); 202 `{"queued": true, "job_id"}` |
| GET | `/revisions/{id}/review/posted` | `{summary, inline, last_job}` for the revision's pull request |

The approve call never calls GitHub. It answers 404 `revision not found` / `no review yet`,
422 for a bad body (the hash must be 64 hex characters), and 409, checked in this order:
`write disabled`, `not a github project`, `preview changed`, `post in progress`. Only **one
post job per pull request** can be queued or running at a time; while one is (including a
job waiting to retry), another approval for that pull request answers 409
`post in progress`, even an identical double-click. Once it has finished, approving the
same preview again queues a new job.

**What is posted.** One summary comment per pull request, updated in place on later posts
(found again through a hidden `<!-- codeguard:summary pr=N -->` marker in a comment written
by the token's user), plus the inline comments you selected: tool findings (critical, high,
medium) and AI-suspected findings, only on changed lines (at most `POST_MAX_INLINE`, default
20). Each batch of up to 30 inline comments is one `COMMENT` review: a one-line header
("CodeGuard inline findings (automated evidence, not an approval).") plus the inline
comments. If GitHub refuses a review, its comments are posted one at a time. Nothing else:
no approve or request-changes review event, no labels, no status checks.

**Neutralisation.** `@mentions`, team mentions, issue and commit cross-references, HTML and
images are neutralised in everything we post, your own draft included, and text cannot
contain our `codeguard:` marker text. Your draft is posted as a blockquote. AI-written text
(summary and drafted change request) is a draft: read it before approving. The preview warns
(`draft text contains approval wording`) when the text to post as the requested changes,
your own draft included, says something like "LGTM", "approved", "looks good to me",
"ship it", "safe to merge" or "good to merge". An inline comment's title sits behind a
`**Title:**` label, so it cannot open a code fence, heading or quote.

**Idempotency.** Re-running the same approval is safe: the summary is skipped when its text
is unchanged and updated otherwise; an inline comment already posted for the same finding
(by fingerprint, for any revision of the pull request) is never posted twice. Inline
comments that failed are retried by the next approval.

**Failures.** Shown in `last_job` of `GET .../posted` (and `error` per inline row). A failed
job never changes the revision or the review. Job `last_error` values:

| `last_error` | Meaning | Retried |
| --- | --- | --- |
| `write disabled` | `GITHUB_WRITE_ENABLED` is off in the worker | no |
| `preview changed` | the text to post or the inline selection changed since approval | no |
| `superseded: head moved` | the pull request has a newer head commit than the revision | no |
| `no review` | the revision has no stored review | no |
| `not a github project` | the project has no GitHub repository | no |
| `github: write permission missing` | the token lacks `Pull requests: Read and write` | no |
| `github: authentication failed` | the token is invalid or expired (401) | no |
| `github: rejected` | GitHub refused the summary (422) or it failed local checks | no |
| `github: not found` | the pull request or repository is gone | no |
| `not found` | the revision, pull request or project row is missing | no |
| `bad payload` | the job's payload is malformed | no |
| `github token not configured` | `GITHUB_TOKEN` is empty in the worker | no |
| `internal error` | any unexpected error, a database error included | no |
| `interrupted` | the worker was killed or crashed mid-post and the 900 s lease expired | no: never re-run |
| `lock timeout, attempts exhausted` | the job's lease expired on its last allowed attempt | no |
| `github: rate limited` / `github: unavailable` | GitHub asked us to wait, at the head check or the summary (before any inline write) | yes, with backoff (3 attempts) |

An inline comment error does not fail the job: the row is stored `failed` with
`github: rejected`, `github: rate limited`, `github: unavailable`,
`github: write permission missing` or `github: not found`, and the summary stays posted.
The inline step also stops starting new writes after 600 s of wall time (the job lease is
900 s): the rest are stored `failed` with `github: unavailable` and the job finishes.

**Live test (opt-in).** `tests/review/post/test_live_post.py` is the one check that verifies
the real GitHub write path; until it is run the path is UNVERIFIED. Run it against a
**scratch repository** and pull request, with a token that has `Pull requests: Read and write`
(`GITHUB_TOKEN` in `backend/.env`): `CG_LIVE_GITHUB_WRITE=1 CG_LIVE_GITHUB_REPO=owner/scratch
CG_LIVE_GITHUB_PR=1 .venv/Scripts/python -W error -m pytest -q
tests/review/post/test_live_post.py`. It creates and then edits one issue comment (containing
`<!-- codeguard:summary pr=N -->` and "CodeGuard live check (safe to delete)") and tries one
inline comment outside the diff, which GitHub must refuse. With `CG_LIVE_GITHUB_PATH` and
`CG_LIVE_GITHUB_LINE` (a line changed in that PR) it also posts one inline review comment
(marker `<!-- codeguard:finding fp=livecheck -->`), sent exactly as the worker sends it, to
check that GitHub accepts that review (fixed one-line body, event `COMMENT`). A fifth test sends a deliberately invalid token and needs network access but no
repository. The token in `backend/.env` must be write-capable for the scratch repository. The
comments are left behind: delete them by hand.

**Known risk.** The job commits its rows once, after the GitHub writes. Some events can
leave GitHub ahead of our rows:

- the worker is killed or crashes mid-post (`start.ps1` stops it with `taskkill /F`). The
  job then shows `interrupted` once its 900 s lease runs out. (A laptop that only sleeps
  does not cause this with a single worker: the same worker wakes up and either finishes
  the job or gets a failed request.)
- a final failure after the writes, for example a database error at the commit, which ends
  the job as `internal error`.
- an ambiguous timeout: the request reached GitHub but no answer came back.

None of these jobs is ever re-run automatically. Re-approving posts again only the inline
comments that are recorded as failed or not recorded at all, so comments that reached
GitHub without being recorded can appear twice. The summary comment self-heals through its
marker.

**Known limits**

- No editing or deleting of inline comments after posting, and no threaded replies.
- Comments appear under the token owner's account (no GitHub App identity).
- The summary comment shows only the newest posted revision.
- No posting for ZIP projects.
- The live path is UNVERIFIED: GitHub's write endpoints have only been exercised against
  fakes. It stays unverified until the owner runs the opt-in live test (see **Live test
  (opt-in)** above).
- `last_job.updated_at` is the job's `run_after` (when its latest attempt was or is due):
  jobs have no separate update timestamp.

## Standards (Plan 3B)

Plan 3B lets the owner write down coding standards that every pull request review applies.
A standard is a **rule** with a `key`, a title, an ecosystem (`python`, `js_ts`, `php`,
`dart`), a severity and one of two kinds. There is no editor UI yet (Plan 3C); everything
below is the API. All endpoints need the bearer token.

**The two kinds of rule**

| Kind | What it is | What it produces |
| --- | --- | --- |
| `executable` | A restricted Semgrep rule that runs in the same Docker sandbox as the other tools. | A **tool-confirmed** finding (`source: tool_confirmed`, tool `semgrep`, rule id `standards.<key>`). Can lead to `request_changes`. |
| `guidance` | Plain text the AI review is told to apply to the changed lines. | An **AI-suspected** finding (`source: ai_suspected`, rule id `standard:<key>`). Never blocks on its own. |

**Starter packs (opt-in).** `GET /standards/packs` lists the packs (`python-core`,
`js_ts-core`, `php-core`, `dart-core`). Nothing is enforced until you adopt a pack:
`POST /standards/packs/{id}/adopt` copies its rules into your organisation's defaults and
answers `{"created": n, "skipped": m}` (rules whose key already exists are skipped, so
adopting twice is harmless). Starter rules use `medium`/`low` severities, so an adopted
pack does not turn ordinary pull requests into `request_changes` by itself. After adoption
the rules are yours: edit, disable or delete them.
`GET /projects/{id}/standards/recommendations` suggests the packs that match the stack of the
project's latest default-branch import snapshot (never a pull request snapshot) and are not
adopted yet (deterministic; no model is called).

**Organisation defaults and project overrides.** A rule created with no `project_id` is an
organisation default and applies to every project. An override changes a default for one
project by key (its `enabled` flag and/or `severity`):

```bash
H="Authorization: Bearer $TOKEN"; J='Content-Type: application/json'
# Adopt a pack for the whole organisation.
curl -s -X POST -H "$H" http://127.0.0.1:8000/standards/packs/python-core/adopt
# In this project only: print statements are now blocking, mutable defaults are ignored.
curl -s -X POST -H "$H" -H "$J" http://127.0.0.1:8000/projects/$PID/standards/override \
  -d '{"key": "no-print-statements", "severity": "high"}'
curl -s -X POST -H "$H" -H "$J" http://127.0.0.1:8000/projects/$PID/standards/override \
  -d '{"key": "no-mutable-default-args", "enabled": false}'
# What actually applies to this project (organisation rules with its overrides applied).
curl -s -H "$H" "http://127.0.0.1:8000/standards?project_id=$PID&include=effective"
```

**An override is a copy, not a link.** The first override for a key copies the
organisation rule (title, body, guidance, severity, enabled) into an active **project row**
with the same key, then applies your change. From then on that project row shadows the
organisation rule by key for this project: later edits, disables or deletes of the
organisation rule do **not** reach a project that has its own row (delete the project row,
`DELETE /standards/{id}`, to follow the organisation rule again). The same holds for
project-level custom rules: `POST /standards` with a `project_id` creates an active project
row, and if an organisation rule with that key exists, the project row shadows it (its own
body included) for this project. Only pending (`suggested`) or `rejected` project rows never
shadow. Other endpoints:
`GET /standards` (organisation rules, or one project's own rules with `project_id`; filters
`status` and `kind`), `PUT /standards/{id}` (replace the fields), `DELETE /standards/{id}`,
and `PATCH /standards/{id}` for the quick toggles `{"enabled": bool}` and/or
`{"severity": "..."}`.

**Executable rules are a restricted Semgrep subset.** The rule body you write holds
`languages` (`python`, `javascript`, `typescript`, `php`, `dart`) and exactly one of
`pattern`, `patterns`, `pattern-either` or `pattern-regex`. Inside `patterns` and
`pattern-either` only pattern-matching operators are allowed, with caps on size, nesting
and regex shape. `id`, `message`, `severity` and `metadata` are added by CodeGuard; `fix`,
`options`, `paths`, anchors, aliases and YAML tags are refused. *Why:* the rule runs inside
the sandbox against untrusted repositories, and Semgrep rules can otherwise rewrite code
(`fix`), change what is scanned or how (`options`, `paths`) or hide a pattern slow enough to
stall the worker. So your text is never written through: it is parsed defensively, checked
against the allow-list, and the file Semgrep reads is **rebuilt canonically** by CodeGuard
(and checked again) for each run, written to a temporary directory, mounted read-only at
`/standards`, then removed. A stored rule that no longer validates is skipped and counted
in the log, never run.

**Validate before saving.** `POST /standards/validate` takes the same fields as a rule
(`kind`, `semgrep_yaml`, `guidance`, and optionally `key`, `title`, `ecosystem`,
`severity`), saves nothing, and answers `{"ok": true, "canonical_yaml": "..."}`, the exact
file that would run, or `422 {"detail": "...", "code": "..."}` with a fixed message. Error
messages never repeat your input.

```bash
curl -s -X POST -H "$H" -H "$J" http://127.0.0.1:8000/standards/validate -d '{
  "kind": "executable", "ecosystem": "python", "key": "no-eval", "title": "No eval",
  "semgrep_yaml": "languages: [python]\npattern: eval(...)\n"}'
```

**Severity semantics.** Severities are `critical`, `high`, `medium`, `low`, `info`
(`critical` is allowed as a rule severity: your choice). An executable rule's severity is
stored on every finding it produces, so it feeds the recommendation like any other tool
finding: a `critical` or `high` standards finding on a **changed line** gives
`request_changes`; `medium` gives `review_carefully`. AI guidance findings are clamped to
the rule's severity (never raised) and, as for all AI findings, never cause
`request_changes` on their own. A project's severity override applies the next time the
tools or the review run.

**Which rules are effective (ecosystem filter).** The effective rules, executable and
guidance alike, are filtered by ecosystem: only rules whose ecosystem is in the snapshot's
detected stack apply (no stack detected: no filter; a stack with only unknown ecosystems,
such as `go`, filters every rule out). The snapshot used: for a pull request review (the
tools run and the AI review) the **head snapshot of the revision being reviewed**, so a
newer snapshot of another pull request never changes it; for `include=effective` and the
recommendations, the latest **default-branch import** snapshot (never a pull request head,
which can carry unreviewed contributor content).

**Guidance rules in the AI review.** Active guidance rules are added to the system prompt
of the AI review, and the model must cite the rule `key` for each issue it reports against
one. The prompt carries at most **20** guidance rules, the first 20 by `key` order (any
further rules are not sent), and each rule's guidance text is flattened to one line and
clipped to **500** characters. A finding naming a key that was not offered is dropped; if no guidance was offered,
the model's `standard` value is cleared and the finding is kept as a plain AI finding.
This happens only for projects in `full_ai` privacy mode (`tools_only` sends nothing) and
only while `standards_enabled` is on.

**Suggestions.**

- *Recommendations* (above) are deterministic: pack ids chosen from the project's stack.
- *AI drafts*: `POST /projects/{id}/standards/suggest` (202, opt-in) queues a
  `suggest_standards` job that asks the model to draft **guidance** rules from the code.
  It needs `full_ai`, a configured provider, `standards_enabled`, a ready snapshot and a
  **default-branch import snapshot**: only that is sampled, never a pull request snapshot.
  Otherwise it answers 409 with a fixed reason (`privacy mode`, `not enabled`,
  `no snapshot`, `no source files`, `too many pending suggestions`,
  `suggestion in progress`). Like every job, it needs a configured `GITHUB_TOKEN` (it does
  not call GitHub): without one the endpoint still answers 202, and the job then fails with
  `github token not configured`. *Privacy and cost:* one model call sends the file tree
  (paths only) and up to **12** source files of the main ecosystem, redacted for secrets and
  cut in size, with no repository name or ids; files with secret-like names (`.env`,
  `secrets.*`, `wp-config*.php`, keys and certificates, ...) are never sampled or listed.
  The call is recorded in `llm_usage` and counts against the monthly token cap
  (`AI_MONTHLY_TOKEN_CAP`). The cap is checked when the job runs, not when it is queued:
  once this month's usage has reached it, the job makes no model call, produces **no
  drafts** and fails with `budget exceeded`. Any other unexpected job error is final too
  (`internal error`, no retry), so a paid call is never repeated.
  Drafts are always guidance-only (the AI never writes Semgrep), are stored as project
  rules with `status: suggested`, **disabled**, and act on nothing until you accept them;
  each carries a line of evidence from the code.
  `POST /standards/{id}/accept` activates a draft (409 when its key is already active at
  organisation level, so a draft cannot shadow an organisation rule);
  `POST /standards/{id}/reject` keeps it as `rejected` so it is not suggested again.

**Changed lines only.** Standards are enforced on the lines a pull request changes: a
standards finding outside the diff is stored with `in_diff: false`, appears only with
`?in_diff=all` and does not affect the recommendation. Reporting existing violations across
the whole codebase ("legacy debt") arrives with the codebase scan (Plan 4).

**Settings** (environment variables, same as the other `.env` keys):

| Setting | Default | Meaning |
| --- | --- | --- |
| `STANDARDS_ENABLED` | `true` | `false` runs no executable standards and sends no guidance or suggestion requests. |
| `STANDARDS_TMP_DIR` | `standards-tmp` | Where per-run rule files are written (relative to `backend/`). It must not be inside the snapshot store, must not overlap the bundled rules directory (`RULES_DIR`: not the same directory, a parent or a child of it), and must not contain `,`, `"` or line breaks; otherwise standards are skipped for that run and the tool run records a note. |

**Tests.** `tests/review/test_e2e_standards.py` runs the whole path with fakes (adopt,
override, poll, tools, AI review). Real Semgrep over every starter rule is opt-in and needs
Docker and the pinned image (nothing is pulled):

```bash
CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q tests/standards/test_live_standards.py
```

**Known limits**

- Executable rules exist only for Semgrep-supported languages (`python`, `javascript`,
  `typescript`, `php`, `dart`); Dart was verified live against Semgrep 1.99.0. Other
  ecosystems (ESLint, PHPStan and similar) can only use guidance rules.
- No autofix: `fix` is refused and findings carry advice only.
- Guidance rules cost input tokens on every review and are advisory; AI guidance quality is
  not measured.
- Rule sets cannot be shared between organisations.
- Rule edits apply to the next review or tools run, not retroactively to stored findings.
- No UI yet (Plan 3C); legacy-debt reporting needs Plan 4.

## Whole-codebase scans (Plan 4)

A scan reviews a whole snapshot (ZIP or GitHub project alike), not a pull request.

**Flow.** `POST /projects/{id}/scans` (body `{"snapshot_id": uuid | null}`; null = the newest
`ready` snapshot) returns 201 with the queued scan. A second create while a scan of the same
snapshot is `queued`/`running` is 409, as is a project without a `ready` snapshot; a snapshot
of another project is 404. The worker then runs `scan_tools` (gitleaks, semgrep, ruff on the
snapshot, in the sandbox) and `scan_report` (hotspot ranking, then the bounded AI pass). Scan
status goes `queued` -> `running` -> `ready` or `failed`; `ai_status` says what the AI did.

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/projects/{id}/scans` | create and queue |
| GET | `/projects/{id}/scans`, `/scans` | newest 100; `/scans` adds `project_name`, `snapshot_ref`, `findings_total`, `severity_counts` |
| GET | `/scans/{id}` | status, `gaps`, `tool_runs`, `counts`, `likely_false_positive`, `hotspots`, AI summary |
| GET | `/scans/{id}/top?limit=` | best findings first (default `SCAN_TOP_FINDINGS`, max 100) |
| GET | `/scans/{id}/findings` | `severity`, `source`, `tool`, `q`, `include_false_positives`, `limit` (max 200), `offset`; returns `{items, total}` |
| GET | `/scans/{id}/export.md` | Markdown report, `text/markdown; charset=utf-8`, `nosniff` |

Scan jobs run only in the worker (`python -m app.worker`), which exits unless `GITHUB_TOKEN` is set, so a
worker with `GITHUB_TOKEN` set must be running; without it a scan stays `queued`. The dashboard has
Scans and Scan report screens for all of this (see the [frontend README](../frontend/README.md)).

Everything is organisation-scoped: an unknown or foreign id is 404. Ordering is severity, then
confidence, then tool-confirmed before AI-suspected, then hotspot rank, path and line.
Counts are computed when read; findings the AI triaged as `likely_false_positive` are left
out of counts, `top` and the default findings list (shown with `include_false_positives=true`,
and reported as `likely_false_positive` in the detail). `q` is a case-insensitive path
substring (at most 200 characters; `%`, `_` and `\` match literally).

**Gaps.** `gaps` lists what the scan did not cover, each `{kind, count, detail, examples}`:
`file_too_large`, `binary_skipped`, `tool_not_run`, `tool_partial`, `findings_capped`,
`nothing_scannable`, `index_limit`, `ai_not_run`, `ai_partial`. A clean report with gaps is not
a clean bill of health.

**Privacy gate.** A `tools_only` project never reaches the AI provider (`ai_status:
"skipped_privacy"`, gap `ai_not_run`); the tools still run. Secrets are redacted from code
before any text is sent, and stored snippets carry the redaction marker, not the secret.

**Settings.** `SCAN_MAX_FINDINGS_PER_TOOL` (2000), `SCAN_TOP_FINDINGS` (20),
`SCAN_AI_MAX_FILES` (15), `SCAN_AI_MAX_FILE_CHARS` (12000), plus the AI settings above
(`AI_PROVIDER`, `AI_MONTHLY_TOKEN_CAP`, ...).

**Fixes are suggestions only.** `suggested_fix` is text; CodeGuard never changes your code.
AI-written text (summary, AI findings, triage notes) is untrusted: the API returns it as plain
text and the export labels it "AI-suggested, untrusted".

**Markdown export.** Paths, titles, snippets and AI text are only ever placed inside fenced
blocks whose fence is longer than any backtick run inside, so they cannot break the document;
there are no tables, headings are fixed text, snippets are cut at 800 characters and at most
500 findings are rendered (the rest are counted in an explicit "N more not shown" line). The
filename comes from the scan id, never from user data.

## Known limits

- **Unportable names.** A ZIP containing a name with `:`, a Windows-reserved name (`CON`,
  `NUL`, ...) or a trailing dot/space is rejected as a whole (422). GitHub import instead skips
  such files and records them in `skipped_paths`.
- **Path length.** Snapshot paths are limited to 1024 characters (and 255 per segment). On
  Windows the store uses extended-length paths, so deep paths work under a normal snapshot root.
- **Path collisions.** If two names alias the same file on disk (for example Windows 8.3 short
  names such as `LONGFI~1.TXT`), the second is skipped and recorded as `path_collision`.
- **`privacy_mode`** is enforced by the AI review (see
  [AI review and verdict (Plan 2D)](#ai-review-and-verdict-plan-2d)): `tools_only` sends nothing.
- **No retention.** Snapshots are never deleted; there is no retention policy yet.
- **Write-once, not write-protected.** The store never overwrites a file, but snapshot files
  are ordinary files on disk and are not made read-only.
- **No login rate limiting.** Acceptable only because the server is bound to localhost.
- **Dev credentials.** The Postgres password in `docker-compose.yml` is for local dev only.
- **Python.** Upgrade to 3.13.9 or newer: 3.13.7 predates a `zipfile` security fix. The design
  does not depend on that fix.
- **Docker ports.** Postgres is on `127.0.0.1:5433` and Redis on `127.0.0.1:6380`.

## Dashboard

A local web UI lives in [`../frontend`](../frontend/README.md): inbox, PR review with
guarded posting, projects (ZIP upload, snapshots, scan button), codebase scans and standards. Start this backend on `127.0.0.1:8000`, then
`cd frontend && npm install && npm run dev` and open <http://localhost:3000>. Setup,
security model and limits are in the frontend README.
