# AI CodeGuard — Plan 1: Foundation and Ingestion

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A running backend that accepts a ZIP upload or a GitHub repo, produces a normalized project snapshot, and detects its technology stack.

**Architecture:** FastAPI + SQLAlchemy/Postgres. Both sources feed one `build_snapshot` function that writes files to a `SnapshotStore` and metadata to the DB. Stack detection reads only the snapshot. No code is ever executed.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, Redis (provisioned only), pytest, httpx, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (sections 5, 7, 8, 8b, 8c, 9 phase 1)

**Later plans (not in this plan):** 2 PR review pipeline (polling, call graph, tools, AI, verdict); 3 standards + comment posting + dashboard UI; 4 whole-codebase scan + report.

## Global Constraints

- Backend in `backend/`, Python/FastAPI/PostgreSQL/SQLAlchemy/Alembic (spec §5).
- Every table has `organization_id` (spec §1, §3); only one organization exists.
- Single user, password login, dashboard/API bound to localhost (spec §8c).
- ZIP limits (spec §8b): 200 MB archive, 50,000 entries; reject path traversal, absolute paths, symlinks; never execute anything.
- Ecosystems are exactly: `php`, `js_ts`, `python`, `dart` (spec §5).
- Snapshots are immutable once created (spec §8).
- Repo content is data, never instructions (spec §8).
- Run tests with `pytest` from `backend/`.

## Review Focus

- ZIP entries with `..`, absolute paths, Windows backslash paths, or symlinks → rejected, nothing written outside the destination.
- ZIP with a single wrapping root folder (`project-main/…`) → prefix stripped so stack detection works.
- Nested ZIPs, non-UTF-8 filenames, and binary files → stored/skipped without crashing, never recursed or executed.
- Empty ZIP, or a project with no recognizable stack → snapshot created with empty ecosystems, not an error.
- GitHub 404, bad token, rate limit, or private repo → a clear typed error and HTTP status, no partial snapshot left behind.

---

### Task 1: Scaffold, config and database

**Files:**
- Create: `backend/pyproject.toml`, `backend/app/main.py`, `backend/app/config.py`, `backend/app/db.py`, `backend/alembic.ini`, `backend/migrations/env.py`, `docker-compose.yml`, `.gitignore`
- Test: `backend/tests/test_health.py`, `backend/tests/conftest.py`

**Interfaces:**
- Produces: `app.main.app: FastAPI`; `app.config.Settings` (fields `database_url`, `snapshot_dir`, `admin_password_hash`, `github_token: str | None`, `max_zip_bytes=200*1024*1024`, `max_zip_entries=50_000`); `app.config.get_settings() -> Settings`; `app.db.Base`, `app.db.get_session() -> Iterator[Session]`; pytest fixtures `client` (TestClient) and `session` (isolated test DB, rolled back per test).

- [ ] **Step 1:** Write `test_health_returns_ok`: `client.get("/health").json() == {"status": "ok"}` with status 200.
- [ ] **Step 2:** Run `pytest tests/test_health.py -v`; expect FAIL (no app).
- [ ] **Step 3:** Create the files above. `git init` at repo root; `docker-compose.yml` runs `postgres:16` and `redis:7`; tests use a separate `codeguard_test` database from env `TEST_DATABASE_URL`.
- [ ] **Step 4:** Run `pytest -v`; expect PASS.
- [ ] **Step 5:** Commit `chore: project scaffold`.

### Task 2: Data model and migration

**Files:**
- Create: `backend/app/models.py`, `backend/migrations/versions/0001_initial.py`
- Test: `backend/tests/test_models.py`

**Interfaces:**
- Produces (all with `id: UUID`, `organization_id: UUID`, `created_at`): `Organization(name)`, `Project(name, source_type: "github"|"zip", github_repo: str|None, privacy_mode: "full_ai"|"tools_only" default "full_ai")`, `Snapshot(project_id, source_ref: str, status: "ready"|"failed", stack: JSON, file_count: int, total_bytes: int)`, `SnapshotFile(snapshot_id, path, size_bytes, sha256, is_binary: bool)`.

- [ ] **Step 1:** Write `test_snapshot_files_belong_to_snapshot` (create org→project→snapshot→2 files, reload, assert relationships and `privacy_mode == "full_ai"` default) and `test_privacy_mode_rejects_unknown_value` (CHECK constraint raises `IntegrityError`).
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement models in `app/models.py` and an Alembic migration that creates them; privacy_mode and status are CHECK-constrained.
- [ ] **Step 4:** Run; expect PASS. Also run `alembic upgrade head` against an empty DB without error.
- [ ] **Step 5:** Commit `feat: data model`.

### Task 3: Single-user login

**Files:**
- Create: `backend/app/auth.py`
- Modify: `backend/app/main.py` (mount router, `POST /auth/login`)
- Test: `backend/tests/test_auth.py`

**Interfaces:**
- Produces: `app.auth.hash_password(p: str) -> str`, `verify_password(p: str, hashed: str) -> bool`, `create_token() -> str`, FastAPI dependency `require_user()` that returns 401 without a valid `Authorization: Bearer <token>`. `POST /auth/login {password}` → `{token}`.

- [ ] **Step 1:** Tests: `test_login_wrong_password_401`, `test_login_correct_password_returns_token`, `test_protected_route_requires_token` (use a trivial `GET /auth/me`; 401 without, 200 with).
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement with `bcrypt`; tokens are signed JWTs (HS256, secret from settings, 12 h expiry).
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: single-user auth`.

### Task 4: Snapshot store

**Files:**
- Create: `backend/app/ingestion/store.py`
- Test: `backend/tests/ingestion/test_store.py`

**Interfaces:**
- Produces: `class SnapshotStore(Protocol)` with `put(snapshot_id: UUID, rel_path: str, data: bytes) -> None`, `get(snapshot_id: UUID, rel_path: str) -> bytes`, `delete_snapshot(snapshot_id: UUID) -> None`; `LocalSnapshotStore(root: Path)` implementing it. `put` raises `ValueError` if `rel_path` is absolute or contains `..` after normalization.

- [ ] **Step 1:** Tests: round trip `put`/`get`; `test_put_rejects_traversal` for `"../x"`, `"/etc/x"`, `"a/../../x"`; `test_delete_snapshot_removes_all_files`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement; resolve the target and assert it stays under `root/<snapshot_id>/`.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: snapshot store`.

### Task 5: Safe ZIP extraction

**Files:**
- Create: `backend/app/ingestion/zip_source.py`
- Test: `backend/tests/ingestion/test_zip_source.py`

**Interfaces:**
- Consumes: `Settings.max_zip_bytes`, `max_zip_entries`.
- Produces: `class IngestError(Exception)` subclasses `ZipTooLarge`, `ZipTooManyEntries`, `UnsafeArchive`, `InvalidArchive`; `@dataclass RawFile(path: str, data: bytes)`; `read_zip(archive: bytes, max_bytes: int, max_entries: int) -> list[RawFile]` — returns normalized POSIX paths with a single common root folder stripped, directories omitted.

- [ ] **Step 1:** Tests (build ZIPs in memory with `zipfile`): `test_reads_files`; `test_strips_single_root_folder` (`proj/a.py`→`a.py`, but not stripped when two top-level items); `test_rejects_dotdot_entry`; `test_rejects_absolute_and_backslash_traversal` (`/etc/x`, `..\\x`, `C:\\x`); `test_rejects_symlink_entry` (set `external_attr` symlink bit); `test_rejects_too_many_entries`; `test_rejects_declared_size_over_limit` (uses `ZipInfo.file_size`, not the archive size, to catch zip bombs); `test_nested_zip_is_kept_as_file_not_extracted`; `test_empty_zip_returns_empty_list`; `test_not_a_zip_raises_invalid_archive`; `test_non_utf8_filename_does_not_crash`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement `read_zip`; check sum of declared uncompressed sizes against `max_bytes` before reading any entry, and cap each read at the declared size.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: safe zip reader`.

### Task 6: GitHub source

**Files:**
- Create: `backend/app/ingestion/github_source.py`
- Test: `backend/tests/ingestion/test_github_source.py`

**Interfaces:**
- Produces: `GitHubAuthError`, `GitHubNotFound`, `GitHubRateLimited` (all `IngestError`); `fetch_repo(repo: str, ref: str | None, token: str, client: httpx.Client | None = None) -> tuple[str, list[RawFile]]` returning `(resolved_commit_sha, files)`. Downloads `GET /repos/{repo}/tarball/{ref}`; extracts in memory with the same path-safety rules as Task 5 (reuse a shared `safe_path(name: str) -> str | None` in `ingestion/paths.py`, refactoring Task 5 to use it).

- [ ] **Step 1:** Tests with `httpx.MockTransport`: `test_fetch_returns_sha_and_files`; `test_401_raises_auth_error`; `test_404_raises_not_found`; `test_403_with_rate_limit_header_raises_rate_limited`; `test_tarball_with_traversal_member_is_rejected`; `test_repo_must_match_owner_slash_name` (`"a b"`, `"../x"` → `ValueError`).
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. Resolve the commit SHA from the tarball's top folder name (`owner-repo-<sha>`).
- [ ] **Step 4:** Run `pytest tests/ingestion -v`; expect PASS (Task 5 tests still green after the `safe_path` refactor).
- [ ] **Step 5:** Commit `feat: github source`.

### Task 7: Snapshot builder

**Files:**
- Create: `backend/app/ingestion/builder.py`
- Test: `backend/tests/ingestion/test_builder.py`

**Interfaces:**
- Consumes: `RawFile`, `SnapshotStore`, `Session`, models from Task 2.
- Produces: `build_snapshot(session: Session, store: SnapshotStore, project: Project, source_ref: str, files: list[RawFile]) -> Snapshot`. Skips ignored directories (`.git`, `node_modules`, `vendor`, `.dart_tool`, `build`, `dist`, `__pycache__`); marks a file binary if it contains a NUL byte in its first 8 KB; stores every non-ignored file, records sha256/size; sets `stack` by calling `detect_stack` (Task 8) on the path list. On any exception: deletes stored files and sets no snapshot row (transaction rolled back).

- [ ] **Step 1:** Tests: `test_ignored_dirs_are_skipped`; `test_binary_flag`; `test_sha256_and_counts`; `test_failure_leaves_no_files_and_no_row` (store raises midway); `test_two_builds_create_two_independent_snapshots`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. Use a stub `detect_stack` returning `{}` until Task 8, then wire it in Task 8.
- [ ] **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit `feat: snapshot builder`.

### Task 8: Technology detection

**Files:**
- Create: `backend/app/analysis/stack.py`
- Modify: `backend/app/ingestion/builder.py` (use real `detect_stack`)
- Test: `backend/tests/analysis/test_stack.py`

**Interfaces:**
- Produces: `detect_stack(paths: list[str], read: Callable[[str], bytes]) -> dict` returning `{"ecosystems": list[str], "frameworks": list[str]}`; ecosystems from {`php`,`js_ts`,`python`,`dart`}; frameworks from {`laravel`,`wordpress`,`symfony`,`react`,`nextjs`,`node`,`express`,`nestjs`,`fastapi`,`django`,`flask`,`flutter`}. Signals: `artisan` + `composer.json` requiring `laravel/framework` → laravel; `wp-config.php` or `wp-content/` → wordpress; `package.json` deps (`next`, `react`, `express`, `@nestjs/core`); `requirements.txt`/`pyproject.toml` containing `fastapi`/`django`/`flask`; `pubspec.yaml` with `flutter:` → flutter.

- [ ] **Step 1:** Tests: one per framework with a minimal fake file set; `test_multiple_ecosystems` (Laravel + `package.json` with react → `php` and `js_ts`, frameworks include both); `test_unknown_project_returns_empty_lists`; `test_malformed_package_json_does_not_crash`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement as a table of signal functions; malformed manifests are skipped. Update `build_snapshot` to call it.
- [ ] **Step 4:** Run `pytest -v`; expect PASS.
- [ ] **Step 5:** Commit `feat: stack detection`.

### Task 9: Projects and snapshots API

**Files:**
- Create: `backend/app/api/projects.py`
- Modify: `backend/app/main.py`
- Test: `backend/tests/api/test_projects_api.py`

**Interfaces:**
- Produces (all require auth): `POST /projects {name, source_type, github_repo?, privacy_mode?}` → 201 project; `GET /projects`; `POST /projects/{id}/snapshots/zip` (multipart `file`) → 201 snapshot with `stack`; `POST /projects/{id}/snapshots/github {ref?}` → 201; `GET /projects/{id}/snapshots`; `GET /snapshots/{id}` (includes `stack`, `file_count`). Error mapping: `UnsafeArchive`/`InvalidArchive`→422, `ZipTooLarge`/`ZipTooManyEntries`→413, `GitHubNotFound`→404, `GitHubAuthError`→502 with message, `GitHubRateLimited`→429. Using a ZIP endpoint on a `github` project (or the reverse) → 409.

- [ ] **Step 1:** Tests via `client`: create+list project; zip upload of a fake Laravel project returns `stack.ecosystems == ["php"]` and `"laravel"` in frameworks; traversal zip → 422 and no snapshot row; oversize → 413; GitHub path with mocked `fetch_repo` → 201; GitHub not found → 404; wrong source type → 409; unauthenticated → 401; uploading the same ZIP twice → two snapshots; empty ZIP → 201 with empty ecosystems.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement routes; inject `SnapshotStore` and the GitHub fetcher as FastAPI dependencies so tests override them.
- [ ] **Step 4:** Run `pytest -v`; expect all PASS. Manual check: `docker compose up -d`, `alembic upgrade head`, `uvicorn app.main:app`, upload a real ZIP via `curl`, confirm the detected stack.
- [ ] **Step 5:** Commit `feat: projects and snapshots api`.

---

## Self-Review (done)

- **Spec coverage:** ingestion layer (T4-T7), ZIP safety (T5), GitHub source (T6), stack detection (T8), org_id on tables and privacy mode field (T2), single login (T3), localhost + Docker Compose (T1). Not in this plan by design: polling, call graph, tools, AI, standards, UI, reports (Plans 2-4).
- **Types:** `RawFile`, `IngestError` family, `SnapshotStore`, and `detect_stack` signatures are used identically in T5-T9.
- **Proportion:** plan is task-level; no function bodies.
