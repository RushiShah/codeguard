# AI CodeGuard — Plan 2A: PR Intake

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A background worker polls GitHub for open PRs of opted-in projects and turns every new PR head commit into a stored *revision*: a full head snapshot, the changed-file list, patches, and changed line ranges — all visible through the API.

**Architecture:** A Postgres job table (`FOR UPDATE SKIP LOCKED`) feeds a single worker process (`python -m app.worker`). A poll job lists open PRs (ETag-conditional), creates `PullRequest`/`PullRequestRevision` rows and enqueues an ingest job per new head SHA. An ingest job lists the PR's files, parses patches into changed line ranges, and builds the head snapshot with the existing Plan 1 fetcher and builder. Nothing is analysed or sent to an AI yet (Plans 2B-2D).

**Tech Stack:** Python 3.12+, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, httpx, pytest (same as Plan 1).

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md`; split and decisions: `docs/superpowers/plans/2026-11-23-plan-2-overview.md`. Builds on Plan 1 (`master`, f92a669; read `backend/README.md`).

## Global Constraints

- Backend lives in `backend/`; run tests from there with `.venv/Scripts/python -W error -m pytest -q` (Postgres via `docker compose up -d postgres`, port 5433). Output must stay pristine (0 warnings).
- Every new table has `id` (UUID), `organization_id` (UUID, indexed), `created_at`; every query is scoped to the default organization (`app/org.py::get_or_create_default_org`).
- Polling, not webhooks; opt-in per project (`review_enabled` default `false`) (spec §8c).
- The GitHub token travels only in the `Authorization` header: never in URLs, logs, exception text/repr, `__context__` chains, or API responses (Plan 1 `github_source.py` pattern: raise outside the `except`).
- GitHub API host is `https://api.github.com` only (constant in code; tests inject a `httpx.MockTransport`). Redirects are not followed.
- PR titles, branch names, file names and patches are untrusted data: stored verbatim up to caps, never executed or evaluated; API returns them as JSON strings only.
- Caps (Settings, with these defaults): `poll_interval_seconds=120`, `max_pr_files=500`, `max_patch_bytes=200000` (per file), JSON response body cap 8 MiB.
- Snapshots are immutable; the head snapshot is built only through `build_snapshot` (Plan 1).
- Commits: no AI/co-author attribution lines; author is the configured git user.
- Plan 2A does **not** run analysis tools, build an index, call an AI, post to GitHub, or add UI.

## Review Focus

- PR opened from a **fork** (head repo differs from base repo): the head snapshot must still be fetchable and the head repo name stored, never used to send the token anywhere but `api.github.com`.
- **Force-push between polls / mid-ingest:** head SHA changes while an ingest job for the old SHA is queued or running → old revision completes or is marked failed cleanly; `latest_head_sha` always points at the newest; no duplicate revision for the same SHA.
- **Missing or huge patches** (binary, >200 KB, >500 files, GitHub's 3000-file ceiling): `patch_available=false` and whole-file ranges, truncation flagged on the revision, no crash, no unbounded memory.
- **Poll failures:** 304 Not Modified, rate limit (429 / 403 with exhausted headers), token unset, network error → job fails or reschedules with a sanitized error and bounded retries (no retry storm, no token in `last_error`).
- **PR closed/merged while an ingest job is queued**, draft→ready transition, and two concurrent pollers (job dedupe key) must neither lose a revision nor create duplicates.

---

### Task 1: Test-DB safety guard and Plan 2 settings

**Files:**
- Modify: `backend/tests/conftest.py`, `backend/app/config.py`, `backend/.env.example`, `backend/README.md`
- Test: `backend/tests/test_conftest_guard.py`

**Interfaces:**
- Produces: `Settings.poll_interval_seconds: int = 120`, `Settings.max_pr_files: int = 500`, `Settings.max_patch_bytes: int = 200_000`; `tests.conftest._assert_test_database(url: str) -> None` raising `RuntimeError` unless the database name ends with `_test`.

- [ ] **Step 1:** Write `test_guard_refuses_non_test_database` (urls ending `/codeguard` and `/prod` raise `RuntimeError`) and `test_guard_accepts_test_database` (`.../codeguard_test` passes); settings tests for the three new defaults.
- [ ] **Step 2:** Run `pytest tests/test_conftest_guard.py -v`; expect FAIL.
- [ ] **Step 3:** Implement the guard and call it before `drop_all`/`create_all` in conftest; add the settings fields; document the three env vars in `.env.example` and the README.
- [ ] **Step 4:** Run the full suite; expect PASS.
- [ ] **Step 5:** Commit `chore: guard destructive test-db reset, add poll settings`.

### Task 2: Models and migration 0003

**Files:**
- Modify: `backend/app/models.py`, `backend/migrations/env.py` (only if imports needed)
- Create: `backend/migrations/versions/0003_pr_intake.py`
- Test: `backend/tests/test_models_pr.py`

**Interfaces:**
- Produces (columns beyond the common three): `Project.review_enabled: bool = False`, `Project.pulls_etag: str|None (255)`, `Project.last_polled_at: datetime|None`; `PullRequest(project_id, number:int, title:str(512), author:str(255), state:'open'|'closed'|'merged', draft:bool, base_ref:str(255), head_ref:str(255), head_repo:str(255), html_url:str(512), latest_head_sha:str(40))` with `UNIQUE(project_id, number)`; `PullRequestRevision(pull_request_id, head_sha:str(40), base_sha:str(40), status:'pending'|'ingesting'|'ready'|'failed', error:str|None (text), snapshot_id:FK snapshots|None, files_total:int, patches_truncated:bool)` with `UNIQUE(pull_request_id, head_sha)`; `PullRequestFile(revision_id, path:str(1024), previous_path:str(1024)|None, status:str(16), additions:int, deletions:int, patch:Text|None, patch_available:bool, changed_ranges:JSON)` with `UNIQUE(revision_id, path)`; `Job(kind:'poll_project'|'ingest_revision', dedupe_key:str(255), payload:JSON, status:'queued'|'running'|'done'|'failed', attempts:int, max_attempts:int=3, run_after:datetime, locked_at:datetime|None, last_error:Text|None)` with a partial unique index on `(kind, dedupe_key)` where `status in ('queued','running')` and an index on `(status, run_after)`. CHECK constraints on every enumerated column, named `ck_<table>_<col>`.

- [ ] **Step 1:** Tests: defaults (`review_enabled False`), duplicate `(project_id, number)` → `IntegrityError`, duplicate `(pull_request_id, head_sha)` → `IntegrityError`, duplicate `(revision_id, path)` → `IntegrityError`, bad enum values → `IntegrityError` for each CHECK, partial unique index allows a second job with the same dedupe key once the first is `done` but rejects it while `queued`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement models and a hand-written migration `0003` (reversible).
- [ ] **Step 4:** Run the tests, then on a scratch DB: `alembic upgrade head`, `alembic check` ("No new upgrade operations detected"), `downgrade 0002`, `upgrade head`; drop the scratch DB.
- [ ] **Step 5:** Commit `feat: pr intake models and migration`.

### Task 3: Patch parser

**Files:**
- Create: `backend/app/review/__init__.py`, `backend/app/review/diff.py`
- Test: `backend/tests/review/test_diff.py`

**Interfaces:**
- Produces: `parse_patch(patch: str | None, line_count: int | None = None) -> list[tuple[int, int]]` — inclusive 1-based line ranges on the **head** side that were added or modified, merged when adjacent/overlapping, ascending; `patch=None` (unavailable) → `[(1, line_count)]` when `line_count` is given and > 0, else `[]`. Never raises on malformed input (returns what it could parse, ignoring garbage lines).

- [ ] **Step 1:** Tests with exact assertions: single hunk `@@ -1,3 +1,4 @@` with one `+` line → one range; two hunks; pure deletion hunk (`+c,0`) → no range; `\ No newline at end of file` ignored; hunk header with no counts (`@@ -5 +5 @@`); adjacent added lines merge (`[(3,4)]`); context lines advance the head line counter, `-` lines do not; CRLF patch; malformed header ignored; empty string → `[]`; `None` with `line_count=10` → `[(1,10)]`; `None` without `line_count` → `[]`; a 2 MB patch of 100k hunks parses in under 2 seconds.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement `parse_patch` with a single linear pass and a precompiled hunk-header regex (no backtracking-prone patterns).
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: unified diff patch parser`.

### Task 4: GitHub API client

**Files:**
- Create: `backend/app/review/github_api.py`
- Test: `backend/tests/review/test_github_api.py`

**Interfaces:**
- Consumes: `app.ingestion.github_source` error classes (`GitHubAuthError`, `GitHubNotFound`, `GitHubRateLimited`, `GitHubUnavailable`) and its repo-name validation.
- Produces: `@dataclass PullSummary(number:int, title:str, author:str, state:str, draft:bool, base_ref:str, head_ref:str, head_repo:str, html_url:str, head_sha:str, base_sha:str)`; `@dataclass ChangedFile(path:str, previous_path:str|None, status:str, additions:int, deletions:int, patch:str|None)`; `@dataclass PullsPage(not_modified: bool, pulls: list[PullSummary], etag: str|None)`; `class GitHubApi(token: str, *, transport: httpx.BaseTransport | None = None, max_body_bytes: int = 8*1024*1024)` with `list_open_pulls(repo: str, etag: str | None = None) -> PullsPage` (paginates `?state=open&per_page=100` following `Link rel=next` only to `api.github.com`; sends `If-None-Match` for page 1; 304 → `not_modified=True`), `get_pull(repo: str, number: int) -> PullSummary`, `list_pull_files(repo: str, number: int, max_files: int) -> tuple[list[ChangedFile], bool]` (second value = truncated; stops paging at `max_files`; GitHub caps at 3000).

- [ ] **Step 1:** Tests via `httpx.MockTransport`: parses a realistic PR JSON (fork PR: `head.repo.full_name` differs; `head.repo` null for deleted forks → `head_repo=""`); pagination via `Link` header; ETag round trip and 304; state mapping (`closed` + `merged_at` → `merged`); `draft` flag; files with missing `patch` → `patch=None`; `max_files` truncation sets the flag; 401/404/403-rate-limit/429/5xx/network error → the right typed error; token never in `str`/`repr` of any exception or its `__cause__`/`__context__` chain (walk it, as in Plan 1's token tests); a `Link: next` pointing at another host is refused; body larger than `max_body_bytes` aborts; non-JSON / wrong-shape JSON → `GitHubUnavailable` (defensive parsing, no `KeyError` leaks); invalid repo/number rejected before any request.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement with `httpx.Client(base_url="https://api.github.com", follow_redirects=False, timeout=httpx.Timeout(10, read=30))`, headers `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `Authorization: Bearer <token>`; stream bodies with a byte cap; use `iter_raw` and reject any non-identity `content-encoding` like Plan 1 does.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: github pull request api client`.

### Task 5: Job queue

**Files:**
- Create: `backend/app/review/jobs.py`
- Test: `backend/tests/review/test_jobs.py`

**Interfaces:**
- Produces: `enqueue(session, kind: str, dedupe_key: str, payload: dict, *, run_after: datetime | None = None) -> Job | None` (returns `None` when an active job with the same `(kind, dedupe_key)` exists; org-scoped); `claim_next(session, *, now: datetime | None = None, lock_timeout_s: int = 900) -> Job | None` (one `queued` job with `run_after <= now` via `FOR UPDATE SKIP LOCKED`, or a `running` job whose `locked_at` is older than `lock_timeout_s`; sets `running`, `attempts += 1`, `locked_at`); `complete(session, job) -> None`; `fail(session, job, error: str, *, retry_in_s: int | None = None) -> None` (error truncated to 2000 chars; requeues with `run_after = now + retry_in_s` while `attempts < max_attempts`, else `failed`). The caller owns commit.

- [ ] **Step 1:** Tests: enqueue dedupe while queued/running, allowed after done/failed; `claim_next` order (oldest `run_after` first) and ignores future `run_after`; two sessions on two connections claim different jobs, never the same one (use real separate connections, not the rollback fixture, and clean up after); stale-lock recovery re-claims after timeout; attempts cap → `failed`; `fail` truncates long errors; `complete` sets `done`; a job whose payload is huge (>64 KB) is rejected by `enqueue` with `ValueError`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement with `select(Job).where(...).with_for_update(skip_locked=True).limit(1)`.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: postgres job queue`.

### Task 6: Poll service

**Files:**
- Create: `backend/app/review/poller.py`
- Test: `backend/tests/review/test_poller.py`

**Interfaces:**
- Consumes: `GitHubApi.list_open_pulls`, `jobs.enqueue`, models from Task 2.
- Produces: `poll_project(session, project: Project, api: GitHubApi, *, now: datetime | None = None) -> PollResult` where `PollResult(new_revisions: int, updated_prs: int, closed_prs: int, not_modified: bool)`. Behaviour: sends `project.pulls_etag`; on 304 only updates `last_polled_at`; for each open PR upserts `PullRequest` (title/author/refs/draft/state, `latest_head_sha`); for a **non-draft** PR whose head SHA has no revision creates `PullRequestRevision(status='pending')` and enqueues `ingest_revision` (`dedupe_key=f"{revision.id}"`); PRs previously `open` that are absent from the open list are re-fetched with `get_pull` and set `closed`/`merged` (revisions kept); stores the new etag and `last_polled_at`; sets nothing for projects without `github_repo` or with `review_enabled=False` (raises `ValueError`).

- [ ] **Step 1:** Tests with a fake `GitHubApi` (a stub class with the same methods): first poll creates PR + revision + job; second poll with 304 changes nothing but `last_polled_at`; new commit on same PR → second revision, `latest_head_sha` updated, first revision untouched; draft PR → PR row, no revision, no job; draft→ready on a later poll → revision created then; PR disappears from the open list and `get_pull` says merged → `merged`; two polls of identical data create no duplicates (idempotent); PR number reused across projects does not collide; `review_enabled=False` → `ValueError`; PR title with 10,000 chars is truncated to 512; fork PR stores `head_repo`; `GitHubRateLimited` propagates unchanged with no partial state committed.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement; the function flushes but does not commit (worker commits per job).
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: pull request poller`.

### Task 7: Revision ingest service

**Files:**
- Create: `backend/app/review/ingest.py`
- Test: `backend/tests/review/test_ingest.py`

**Interfaces:**
- Consumes: `GitHubApi.list_pull_files`, `parse_patch`, `fetch_repo`/`FetchResult` (`app.ingestion.github_source`), `build_snapshot`, `SnapshotStore`.
- Produces: `ingest_revision(session, store: SnapshotStore, revision: PullRequestRevision, api: GitHubApi, fetcher: Callable[[str, str | None, str], FetchResult], token: str, settings: Settings) -> None`. Behaviour: sets `ingesting`; lists changed files (cap `settings.max_pr_files`), for each stores `PullRequestFile` with `patch` truncated to `settings.max_patch_bytes` (then `patch_available=False`, `changed_ranges` whole-file via `parse_patch(None, line_count)` where `line_count` is derived after the snapshot is built from the stored file, else `[]`), otherwise `changed_ranges=parse_patch(patch)`; builds the head snapshot with `fetcher(<base repo>, revision.head_sha, token)` then `build_snapshot(..., source_ref=f"pr:{number}@{head_sha[:12]}")`; sets `snapshot_id`, `files_total`, `patches_truncated`, status `ready`. If the PR's `latest_head_sha` no longer equals `revision.head_sha` the revision is still completed (history is kept). On any `IngestError`/`GitHub*` error: status `failed` with a **sanitized fixed-category message** (e.g. `"github: not found"`, `"archive: unsafe path"`), no token or response body text; non-ingest exceptions propagate (job retry).

- [ ] **Step 1:** Tests (fake api + fake fetcher returning `RawFile`s, real builder and `LocalSnapshotStore` in `tmp_path`): happy path (files, ranges from a known patch, snapshot attached, `ready`); missing patch → whole-file range using the stored file's line count; oversize patch truncated and flagged; `max_pr_files` truncation sets `patches_truncated`; fetcher raising `GitHubNotFound` → `failed`, message has no token, no snapshot row, no files in the store; `UnsafeArchive` → `failed`; renamed file stores `previous_path`; removed file has no ranges; head snapshot failure after files were listed leaves no `PullRequestFile` rows (all-or-nothing via savepoint); re-running ingest on a `failed` revision succeeds (idempotent: clears prior files first); superseded head SHA (latest moved on) still completes.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement within `session.begin_nested()`; never log patches.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: pull request revision ingest`.

### Task 8: Worker loop

**Files:**
- Create: `backend/app/worker.py`
- Test: `backend/tests/review/test_worker.py`

**Interfaces:**
- Consumes: `jobs`, `poll_project`, `ingest_revision`, `Settings`.
- Produces: `schedule_polls(session, *, now: datetime | None = None) -> int` (enqueues `poll_project` for each `review_enabled` GitHub project whose `last_polled_at` is null or older than `poll_interval_seconds`; dedupe key = project id; returns count); `run_one(session_factory, store, make_api, fetcher, *, now=None) -> bool` (claims one job, runs the matching handler in its own transaction, commits on success, `fail(...)` with a sanitized error and back-off `min(60 * 2**attempts, 900)` on `GitHubRateLimited`/`GitHubUnavailable`/unexpected errors, `GitHubAuthError` and "token not configured" fail without retry; returns whether a job ran); `main() -> None` (loop: `schedule_polls`, drain `run_one` until it returns False, sleep 5 s, handle SIGINT/SIGTERM cleanly; refuses to start when `github_token` is unset — logs one clear line and exits 2). Entry point: `python -m app.worker`.

- [ ] **Step 1:** Tests: `schedule_polls` selects only eligible projects and is idempotent; `run_one` executes a poll job end to end with fakes and commits; handler exception → job `queued` with later `run_after` and sanitized `last_error` (no token, no traceback text); auth error → `failed` immediately; unknown job kind → `failed`; no jobs → `False`; a crash mid-handler rolls back that job's data but records the failure; stale `running` job is recovered; `main()` exits 2 with the log line when the token is unset (test by calling a `_preflight(settings) -> int` helper).
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement; worker builds `GitHubApi(settings.github_token)` per run, uses `fetch_repo` as the fetcher and `LocalSnapshotStore(Path(settings.snapshot_dir))`.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: review worker loop`.

### Task 9: PR API

**Files:**
- Create: `backend/app/api/pulls.py`
- Modify: `backend/app/main.py` (mount router), `backend/app/api/projects.py` (only if a shared helper is needed)
- Test: `backend/tests/api/test_pulls_api.py`

**Interfaces:**
- Produces (all auth-required, org-scoped, plain `def`): `PATCH /projects/{id}` body `{review_enabled: bool}` → project (409 if the project is not a GitHub project); `POST /projects/{id}/poll` → 202 `{"queued": bool}` (enqueues `poll_project`; `queued=false` when one is already active; 503 `{"detail":"GitHub is not configured"}` when no token); `GET /projects/{id}/pulls` → list of `PullOut{id, number, title, author, state, draft, base_ref, head_ref, head_repo, html_url, latest_head_sha, latest_revision_status|null}` newest first; `GET /pulls/{id}` → `PullDetailOut` = `PullOut` + `revisions: [RevisionOut{id, head_sha, base_sha, status, error, snapshot_id, files_total, patches_truncated, created_at}]`; `GET /revisions/{id}/files` → `[FileOut{path, previous_path, status, additions, deletions, patch_available, changed_ranges}]` (patch text **not** included; `?include_patch=true` returns it, capped at 200 KB per file already). Unknown/other-org ids → 404.

- [ ] **Step 1:** Tests: auth required on every route (401); enable review on a GitHub project, 409 on a ZIP project; poll endpoint enqueues once and reports `queued=false` the second time; token unset → 503 with no token echo; lists/details/files return the stored data with the exact field sets (assert the key sets); patch hidden by default and shown with the flag; 404 for unknown ids; response never contains `organization_id`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement the router and Pydantic response models.
- [ ] **Step 4:** Run the suite; expect PASS.
- [ ] **Step 5:** Commit `feat: pull request api`.

### Task 10: End-to-end wiring, launcher and docs

**Files:**
- Modify: `start.ps1` (also launch the worker), `backend/README.md`
- Test: `backend/tests/review/test_e2e_pr_intake.py`

**Interfaces:**
- Consumes: everything above.
- Produces: README section "PR review (Plan 2A)" (enable a project, token needs `pull requests: read` and `contents: read`, run the worker, what is stored, known limits); `start.ps1` starts the worker as a second process when `GITHUB_TOKEN` is set in `.env` and stops it when the API stops.

- [ ] **Step 1:** Write `test_e2e_fork_pr_flow`: a fake GitHub (`MockTransport`) serving a fork PR with 3 changed files (one rename, one with no patch), a tarball for the head SHA; project created via the API with `review_enabled`; `POST /projects/{id}/poll`; run `schedule_polls` + `run_one` until idle; assert via the API: PR listed, revision `ready`, snapshot attached with the correct stack, file ranges correct, a second identical poll is a 304 no-op, a new head SHA creates revision 2, and the token string appears nowhere in any response or in `Job.last_error`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Wire the missing pieces (fakes injectable through `run_one`'s factories), update `start.ps1` and the README.
- [ ] **Step 4:** Run the full suite (`-W error`); expect PASS. Then a manual check: `powershell -ExecutionPolicy Bypass -File D:/codeguard/start.ps1` with a throwaway `.env` and no token → API starts, worker is skipped with one clear message; delete the throwaway `.env`.
- [ ] **Step 5:** Commit `feat: wire pr intake worker, launcher and docs`.

---

## Self-Review (done)

- **Spec coverage (§9 phase 2, PR flow steps 1-3 and 9):** polling + opt-in (T6, T8, T9), revisions per head SHA incl. force-push (T2, T6), changed files/patches/ranges (T3, T7), full head snapshot reusing Plan 1 (T7), draft skip and closed/merged tracking (T6), API visibility (T9). Steps 4-8 and 10 of the spec PR flow (index, tools, AI, verdict, comments) belong to 2B-2D/Plan 3 by the split. Phase-2 test running and standards are later plans.
- **Types:** `PullSummary`, `ChangedFile`, `PullsPage`, `FetchResult`, `PollResult`, `parse_patch`, `enqueue/claim_next/complete/fail`, and `run_one` signatures are used identically across tasks 4-9.
- **Proportion:** task-level signatures and test assertions only; no function bodies.
- **Open assumption (needs a real token to verify, flagged in the overview):** tarball-by-SHA from the base repo for fork PRs.
