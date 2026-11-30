# Plan 3A — GitHub Comment Delivery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the owner turn a stored review into a precise message on the pull request: edit the draft change request, see exactly what would be posted, approve it, and have it posted as one updatable summary comment plus a few de-duplicated inline comments — and never anything without that explicit approval.

**Architecture:** Pure rendering functions build the summary and inline comment bodies (untrusted AI/tool text neutralised) and a `preview_hash` over exactly what would be posted. API endpoints expose draft edit, preview and approve. Approve enqueues a `post_review` job carrying the approved hash and inline selection; the job recomputes the preview, refuses if it differs, checks the PR head has not moved, then writes through new `GitHubApi` write methods and records every posted comment so reposting is idempotent.

**Tech Stack:** Python 3.13 venv, existing `GitHubApi` (httpx), SQLAlchemy/Alembic, worker job queue (Plans 2A-2D).

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§8b "update the existing summary comment instead of adding new ones; do not re-post identical inline comments; skip drafts; summary + inline comments (GitHub suggestion blocks where small); draft change-request text shown for the lead to edit before posting"; §8c "posted after the owner reviews them in the dashboard (no automatic posting by default)"; §4 never claim "safe"). Overview: `docs/superpowers/plans/2026-11-30-plan-3-overview.md`.

## Global Constraints

- Run tests from `D:/codeguard/backend` with `.venv/Scripts/python -W error -m pytest -q tests` (plain `pytest .` breaks on leftover `backend/snapshots/*/tests`). Baseline: 2277 passed, 17 skipped. DB tests use Postgres on 127.0.0.1:5433 (`docker start codeguard-postgres-1` if connections time out); test DB names end `_test`.
- **No real GitHub write in any normal test.** Tests use fake transports/fake API objects. A conftest autouse guard makes every `GitHubApi` write method raise `AssertionError("real GitHub write attempted in a test")` unless a test overrides it. The only real-GitHub test is opt-in (`CG_LIVE_GITHUB_WRITE=1`) and **must not be run by implementers** (UNVERIFIED in the report).
- **Nothing is posted without explicit approval.** Defence in depth, all enforced and each pinned by a test whose fake API raises on any write: (1) `settings.github_write_enabled` must be true (default false); (2) the approve request must carry the `preview_hash` of the current preview; (3) the job recomputes the preview and refuses when its hash differs from the approved one; (4) the PR head must still equal the revision's head SHA. No code path posts from ingest, analysis, tools or review jobs.
- **Review events are always `COMMENT`.** Never send `APPROVE` or `REQUEST_CHANGES`.
- **Untrusted text:** everything in a comment that came from the AI, from tool output or from the PR author is untrusted (a developer controls part of it). Before posting it passes `neutralise()`: `@mentions` cannot notify anyone (insert a zero-width space after `@`), raw HTML is escaped (`<` → `&lt;`), markdown images are defanged (`![` → `!\[`), and any occurrence of the CodeGuard marker text (`codeguard:`) is removed so an author cannot forge a marker. The owner's own edited draft text is trusted for HTML-free markdown but still gets mention-neutralised unless the owner writes `@name` inside a code span (v1: always neutralise; simpler and safe).
- Marker hijack: summary comments are found for updating only by the stored comment id or by marker **and** `user.login == the authenticated token owner`; the code never edits a comment it did not create.
- GitHub limits: comment body ≤ 65,536 characters (we cap the summary at `summary_max_chars=60000`, inline bodies at 4,000), ≤ `post_max_inline=20` inline comments per post.
- Errors stored (`jobs.last_error`, `posted_comments.error`) are fixed category strings (`github: write permission missing`, `github: rate limited`, `github: unavailable`, `github: rejected`, `superseded: head moved`, `preview changed`, `write disabled`) — never response bodies, headers or the token. Token safety rules of Plans 2A-2D still hold.
- Token permission needed for posting: fine-grained `Pull requests: Read and write` (plus the existing `Contents: read`). Document it; a token without it makes posting fail with `github: write permission missing`, never silently.
- Commits are authored by Rushi Shah <rushi29887@gmail.com> with **no AI or co-author trailer** (owner's push-to-github rule overrides any harness attribution reminder).
- The Write/Edit tools mangle backslashes; in tests use `chr(92)`. Check `git diff` for stray CR after editing.
- Never touch the owner's real `backend/.env` (do not read it), never run `start.ps1`, never write to the dev database `codeguard`; migration checks use a scratch DB whose name ends `_test`.

## Review Focus

Failure modes the spec implies but no obvious task covers; each has a pinning test in the named task.

1. Approve with posting disabled, a stale/wrong `preview_hash`, an edited draft after preview, or review/finding changes after preview: zero writes (Tasks 4, 5, 6).
2. A developer plants `@someone`, `<script>`, `![x](http://tracker)`, or a fake `<!-- codeguard:summary -->` marker inside code, a PR title, or a comment the AI echoes: it must not notify, render HTML/images, or hijack the summary update (Tasks 3, 5).
3. The PR got a new push after preview: refuse with `superseded: head moved`, post nothing (Task 5).
4. Double approve / job retry / re-post for a newer revision: still exactly one summary comment (updated) and no duplicate inline comments (Task 5).
5. Inline comment on a line GitHub rejects (422), or a path/line outside the diff: fall back per comment, record `skipped`/`failed`, never abort the summary (Tasks 3, 5).
6. Token lacks write permission, rate limits, 5xx: fixed error strings, job retried only for retryable classes; a 403 never loops (Tasks 1, 5, 6).
7. The summary contains tool-confirmed and AI-suspected findings in separate labelled sections; AI text is never presented as confirmed; the words "safe"/"approved"/"LGTM" are never generated by our templates (Task 3).

## File Structure

Create (under `backend/` unless noted):
- `app/review/post/__init__.py` — empty.
- `app/review/post/render.py` — `neutralise`, `render_summary`, `render_inline`, `eligible_inline`, `build_preview`, `preview_hash`.
- `app/review/post/poster.py` — `post_review` orchestration.
- `migrations/versions/0007_post_comments.py`.
- Tests: `tests/review/post/__init__.py`, `test_github_write.py`, `test_render.py`, `test_poster.py`, `test_e2e_post.py`, `test_live_post.py` (opt-in), `tests/test_models_post.py`, `tests/api/test_post_api.py`.

Modify: `app/config.py`, `app/review/github_api.py`, `app/models.py`, `app/worker.py`, `app/api/pulls.py`, `tests/conftest.py`, `backend/README.md`.

---

### Task 1: Settings and GitHub write methods

**Files:**
- Modify: `app/config.py`, `app/review/github_api.py`, `tests/conftest.py`
- Test: `tests/review/post/__init__.py`, `tests/review/post/test_github_write.py` (follow the fake-transport style of `tests/review/test_github_api.py`)

**Interfaces:**
- Produces (`config.py`): `github_write_enabled: bool = False`, `post_max_inline: int = 20`, `summary_max_chars: int = 60000`.
- Produces (`github_api.py`):
  - `GitHubRejected(IngestError)` — GitHub answered 422 to a write (validation: bad line, stale commit); distinct from `GitHubNotFound`. Add to `__all__`.
  - `IssueComment(id: int, user_login: str, body: str)` frozen dataclass.
  - `GitHubApi.get_authenticated_login(self) -> str` — `GET /user`, returns `login`; cached per instance.
  - `GitHubApi.list_issue_comments(self, repo: str, number: int, max_pages: int = 10) -> list[IssueComment]` — `GET /repos/{repo}/issues/{number}/comments?per_page=100`, same Link validation as the existing paginators.
  - `GitHubApi.create_issue_comment(self, repo: str, number: int, body: str) -> int` and `update_issue_comment(self, repo: str, comment_id: int, body: str) -> None` (`PATCH /repos/{repo}/issues/comments/{id}`).
  - `GitHubApi.create_pull_review(self, repo: str, number: int, commit_id: str, comments: list[InlineComment]) -> list[int]` — `POST /repos/{repo}/pulls/{number}/reviews` with `event: "COMMENT"`, `body: ""`, `comments: [{path, line, side: "RIGHT", body}]`; returns the created review-comment ids (fetch via the response `id` then `GET .../reviews/{id}/comments`, or use the ids the API returns — **verify against the GitHub REST docs / a recorded fixture and pin the shape in the test**).
  - `GitHubApi.create_pull_comment(self, repo: str, number: int, commit_id: str, comment: InlineComment) -> int` — single `POST /repos/{repo}/pulls/{number}/comments` fallback.
  - `InlineComment(path: str, line: int, body: str)` frozen dataclass.
- Write requests send JSON bodies; every write validates its inputs before any request (`_check_repo`, positive ints, `commit_id` is 40-hex, `path` non-empty ≤1024 without NUL/`..`, `line >= 1`, `body` non-empty ≤ 65,536 chars → `ValueError`). Write status mapping (a new `_raise_for_write_status` or equivalent; do **not** change the read path): 401 → `GitHubAuthError`, 403 → `GitHubAuthError` ("write permission missing" wording in the exception text; rate-limit 403/429 → `GitHubRateLimited` as today), 404 → `GitHubNotFound`, **422 → `GitHubRejected`**, others → `GitHubUnavailable`. Responses are size-capped and parsed like the reads. The token stays in the Authorization header only; exception text never contains bodies or tokens (raise outside `except` blocks, as the existing code does).
- `tests/conftest.py`: autouse fixture patching the five write methods on `GitHubApi` to raise `AssertionError("real GitHub write attempted in a test")`; tests inject fake transports through a fixture/helper that bypasses the guard explicitly (document how).

- [ ] **Step 1: Write failing tests** with a recording fake transport: each write sends the exact method/URL/JSON (assert full bodies, `event == "COMMENT"`, `side == "RIGHT"`), returns the parsed id(s); input validation raises `ValueError` without a request; status mapping table (401, 403 plain, 403 rate-limited, 429, 404, 422, 500) → exact exception classes; the token never appears in any exception text/repr; `get_authenticated_login` caches (one request for two calls); `list_issue_comments` paginates and stops at `max_pages`; the autouse guard fires for a bare `GitHubApi(...).create_issue_comment(...)` and can be bypassed deliberately.
- [ ] **Step 2: Run** `.venv/Scripts/python -W error -m pytest -q tests/review/post`, expect FAIL.
- [ ] **Step 3: Implement.** **Step 4: Run** new tests then the full suite, expect PASS.
- [ ] **Step 5: Commit** `feat: github write methods behind a test guard`.

---

### Task 2: Models and migration

**Files:**
- Modify: `app/models.py`
- Create: `migrations/versions/0007_post_comments.py`
- Test: `tests/test_models_post.py`

**Interfaces:**
- Produces models (follow `_Common`, naming and the migration style of 0006):
  - `ReviewDraft`, table `review_drafts`: `revision_id` UUID FK `pull_request_revisions.id` indexed, UNIQUE `uq_review_drafts_revision_id`; `body` Text; `updated_at` DateTime(timezone=True) (default now); `seeded_hash` String(64) null (sha256 of the AI/deterministic default text the draft started from).
  - `PostedComment`, table `posted_comments`: `pull_request_id` UUID FK `pull_requests.id` indexed; `revision_id` UUID FK nullable; `kind` String(16) CHECK `ck_posted_comments_kind in ('summary','inline')`; `dedupe_key` String(128) (`"summary"` or the finding fingerprint); UNIQUE `uq_posted_comments_pr_kind_key (pull_request_id, kind, dedupe_key)`; `github_comment_id` BigInteger null; `path` String(1024) null; `line` Integer null; `body_hash` String(64); `status` String(16) CHECK `ck_posted_comments_status in ('posted','failed','skipped')`; `error` String(64) null; `posted_at` DateTime(timezone=True) null.
  - `Job.__table_args__` `ck_jobs_kind` also allows `'post_review'` (model and migration).
- Migration 0007 (`down_revision = "0006"`): creates both tables (with indexes) and swaps `ck_jobs_kind`; downgrade deletes `post_review` jobs first, drops tables, restores the 0006 set exactly.

- [ ] **Step 1: Write failing tests**: both unique constraints reject duplicates; each CHECK rejects a bad value and accepts good ones; defaults; round trips; `Job(kind="post_review")` accepted, `"bogus"` rejected.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** models and migration.
- [ ] **Step 4: Verify the migration against a scratch database whose name ends `_test` only** (confirm the URL via `get_settings().database_url` with `DATABASE_URL` set in the process environment; never read `.env`; never the `codeguard` DB): `upgrade head` → seed a `post_review` job and rows → `downgrade 0006` → `upgrade head`; drop the scratch DB.
- [ ] **Step 5: Run** new tests then the full suite, expect PASS. **Step 6: Commit** `feat: review draft and posted comment models`.

---

### Task 3: Rendering, neutralising and preview hash

**Files:**
- Create: `app/review/post/render.py`
- Test: `tests/review/post/test_render.py`

**Interfaces:**
- Consumes: `Review`, `Finding`, `PullRequestFile.changed_ranges`, `PullRequestRevision`, `PullRequest`, `ReviewDraft`, `Settings`.
- Produces:
  - `neutralise(text: str) -> str` per the Global Constraints (mentions, raw HTML, images, marker text, NUL/lone surrogates, trailing/leading whitespace trimmed).
  - `InlineCandidate(finding_id: uuid.UUID, path: str, line: int, severity: str, title: str, body: str, eligible: bool, reason: str | None)` frozen dataclass.
  - `Preview(summary_body: str, inline: list[InlineCandidate], hash: str, warnings: list[str])`.
  - `default_draft_text(review: Review, findings: Sequence[Finding]) -> str` — the AI's `ai_change_request` when present and `ai_status == "done"`; otherwise a deterministic polite text built only from in-diff tool-confirmed findings (`Please address the following before this can be merged:` + one bullet per finding with `path:line — title (rule)`), or `No blocking issues were found by the automated checks.` when none — never the words "safe", "approved", "LGTM".
  - `build_preview(session: Session, revision: PullRequestRevision, settings: Settings, *, inline_ids: Collection[uuid.UUID] = ()) -> Preview`.
  - `preview_hash(summary_body: str, inline: Sequence[InlineCandidate]) -> str` — sha256 hex over the summary body and the sorted `(finding_id, path, line, body)` of the **selected, eligible** inline comments (the `hash` field of `Preview` is `preview_hash(...)` of the same).
- Summary layout (Markdown, in this order): title line `### CodeGuard review`; `> Automated evidence for the reviewer — not an approval.`; the recommendation in words (`Request changes` / `Review carefully` / `No blocking issues found by automated checks`) followed by its reasons as a bullet list (reasons are already fixed strings from `verdict.py` but still pass `neutralise`); `#### Requested changes` followed by the owner's draft (`ReviewDraft.body`) or `default_draft_text`; `#### Tool-confirmed findings (changed lines)` — up to 20 rows `| severity | where | rule | title |` (sorted severity then path/line; remainder summarised `and N more`); `#### AI-suspected (unverified)` — up to 10 bullets labelled as unverified; hidden footer lines `<!-- codeguard:summary pr={number} -->` and visible `Revision {head_sha[:7]} · generated by CodeGuard`. Whole body capped at `settings.summary_max_chars` (truncate the lowest sections first, keep the marker and footer; add `… truncated`).
- Inline candidates: all in-diff `tool_confirmed` findings with severity critical/high/medium and all in-diff `ai_suspected` findings, each with `eligible` true only if the finding's path is a changed file of the revision, `1 <= line`, and `line` lies inside the file's `changed_ranges` (use the finding's `start_line`; inclusive ranges, tolerate malformed range entries) — otherwise `eligible=False` with `reason` `outside changed lines` / `file not in PR`; at most `settings.post_max_inline` are **selected** (those whose ids are in `inline_ids`, eligible only, highest severity first; extras get reason `over limit`). Body: `**{severity}** · {tool or "AI-suspected (unverified)"} · {rule_id}\n\n{title}\n\n{why or description}` + (`\n\nSuggested fix: {suggested_fix}` if present), all via `neutralise`, capped 4,000 chars, plus the marker `<!-- codeguard:finding fp={fingerprint[:16]} -->`.

- [ ] **Step 1: Write failing tests**: `neutralise` table (`@octocat`, `@org/team`, `email@x.io` must not notify — define precisely: insert U+200B after every `@` that starts a word-like token; `<script>`, `<img src=x onerror=...>`, `![t](http://a)`, `<!-- codeguard:summary pr=1 -->` and `codeguard:finding` text removed/neutralised, NUL/surrogates cleaned, idempotent when applied twice); summary golden test (exact Markdown for a small review with one tool finding, one AI finding, a draft); default text variants (AI done / AI failed / no findings); none of our templates produce "safe"/"approved"/"LGTM" (check across a grid, case-insensitive; note user-supplied draft text is the owner's responsibility and is not scanned); size cap with 200 findings; eligibility cases (inside/outside ranges, missing file, malformed ranges, line 0); selection limit and ordering; hash stability (same inputs same hash; changing the draft, a finding body, the selected set or the order of ids does/doesn't change it as appropriate — order of `inline_ids` must NOT change it); a developer-planted finding title with `@someone` and a fake marker is neutralised in both summary and inline body.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite, expect PASS.
- [ ] **Step 5: Commit** `feat: neutralised comment rendering and preview hash`.

---

### Task 4: Draft and preview API

**Files:**
- Modify: `app/api/pulls.py`
- Test: `tests/api/test_post_api.py`

**Interfaces:**
- Consumes: Task 3 `build_preview`; the org-scoping helper `_org_revision` and auth of the existing review routes (read how `GET /revisions/{id}/review` is written and mirror it).
- Produces routes (same auth/org scoping; 404 `{"detail":"revision not found"}`; 404 `{"detail":"no review yet"}` when the revision has no `Review`):
  - `GET /revisions/{revision_id}/review/draft` → `{body: str, is_default: bool, updated_at: datetime | None}`.
  - `PUT /revisions/{revision_id}/review/draft` body `{body: str}` (1..20000 chars after strip, else 422; extra fields forbidden) → same shape with `is_default=false`; upserts `ReviewDraft` (store `seeded_hash` on first save). A later `PUT` replaces the body.
  - `GET /revisions/{revision_id}/review/preview?inline=<id>&inline=<id>…` → `{summary_body, inline: [{finding_id, path, line, severity, title, body, eligible, reason}], preview_hash, write_enabled: bool, head_sha, warnings}` (query ids validated as UUIDs, max 100; unknown/other-revision ids ignored with a warning). Pure read: never writes to GitHub.
- [ ] **Step 1: Write failing tests**: 200 shapes; draft default vs saved; PUT validation (empty, whitespace-only, 20001 chars, extra field → 422; auth required → 401); preview contains the edited draft; preview_hash changes after PUT; `inline` ids select; unknown ids produce a warning; `write_enabled` mirrors the setting; 404s; org scoping equals the analysis route; no `fingerprint`/`organization_id` in any response.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite, expect PASS.
- [ ] **Step 5: Commit** `feat: review draft and preview endpoints`.

---

### Task 5: Posting orchestration

**Files:**
- Create: `app/review/post/poster.py`
- Test: `tests/review/post/test_poster.py` (a `FakeApi` recording every call in `tests/review/post/conftest.py`)

**Interfaces:**
- Consumes: Tasks 1-3; `PostedComment`, `PullRequest`, `Project.github_repo`, `GitHubApi`.
- Produces: `post_review(session: Session, revision: PullRequestRevision, api: GitHubApi, settings: Settings, *, approved_hash: str, inline_ids: Collection[uuid.UUID]) -> PostResult` where `PostResult(summary: str, inline_posted: int, inline_skipped: int, inline_failed: int)` (`summary` in `created|updated|unchanged`). Flushes, never commits; every error is raised as a typed exception from a small set defined here: `PostRefused(category: str)` with categories `write_disabled`, `preview_changed`, `superseded`, `no_review`, `not_github` (fixed strings; messages never carry free text); GitHub exceptions (`GitHubAuthError`, `GitHubRateLimited`, `GitHubUnavailable`, `GitHubNotFound`) propagate unchanged for the job layer to classify.

Algorithm, in order (no GitHub write may happen before step 4):
1. Refuse (`write_disabled`) unless `settings.github_write_enabled`; refuse (`not_github`) when the project has no `github_repo`; refuse (`no_review`) without a `Review`.
2. `preview = build_preview(session, revision, settings, inline_ids=inline_ids)`; refuse (`preview_changed`) when `preview.hash != approved_hash`.
3. `api.get_pull(repo, number).head_sha != revision.head_sha` → refuse (`superseded`).
4. **Summary:** `body_hash = sha256(summary_body)`. Find the target comment: the stored `PostedComment(kind="summary", dedupe_key="summary")` id for this PR; if none or the update returns `GitHubNotFound`, list the PR's issue comments and pick the one whose body contains `<!-- codeguard:summary pr={number} -->` **and** whose `user_login == api.get_authenticated_login()`. Update it when found (skip the write and report `unchanged` when the stored `body_hash` already equals the new one and the comment exists), else create. Upsert the `PostedComment` row (`status posted`, new id/hash/`revision_id`, `posted_at`).
5. **Inline:** for each selected eligible candidate in preview order: skip (`inline_skipped`, row `status skipped`) when a `PostedComment(kind="inline", dedupe_key=<fingerprint>)` for this PR already has `status posted`; otherwise collect. Post the collected ones with `create_pull_review(..., commit_id=revision.head_sha, ...)`; on `GitHubRejected` fall back to `create_pull_comment` one by one — a per-comment `GitHubRejected` marks that comment `failed` with error `github: rejected` and continues. Record a `PostedComment` row per comment (`posted` with id, or `failed`). A summary success is never rolled back by inline failures.
6. Return the counts. Log one info line (PR number, counts) — no bodies, no tokens.

- [ ] **Step 1: Write failing tests** with the recording `FakeApi` (a `FakeApi` whose every write raises when the test says "no writes allowed"): **gating** — `write_disabled`, wrong `approved_hash`, an edited draft after the preview was approved, a changed selection, `superseded`, `no_review`, `not_github`, each with zero write calls recorded (assert `api.writes == []`); **create** — first post creates the summary and inline comments, rows recorded, exact bodies posted equal the preview bodies; **idempotency** — second call with the same preview posts nothing (`unchanged`, inline skipped), a newer revision's preview with a changed body updates the same summary comment id (no second create) and re-posts only inline comments with new fingerprints; **stale stored id** — update raises `GitHubNotFound` → falls back to marker search; **marker hijack** — a marker comment authored by another user is ignored (a new comment is created, the other user's comment untouched); **inline fallback** — batch raises `GitHubRejected`, per-comment fallback posts the good ones and records the rejected one as `failed`; **errors** — `GitHubAuthError`/`GitHubRateLimited`/`GitHubUnavailable` from the summary step propagate and leave no `posted` row; rows are not recorded as posted for failed writes; **no token or body text** in any stored row's `error`.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite, expect PASS.
- [ ] **Step 5: Commit** `feat: idempotent review posting`.

---

### Task 6: Worker job, approve API, posted status, docs, end-to-end

**Files:**
- Modify: `app/worker.py`, `app/api/pulls.py`, `backend/README.md`, `tests/conftest.py`
- Test: `tests/review/test_worker.py` (extend), `tests/api/test_post_api.py` (extend), `tests/review/post/test_e2e_post.py`

**Interfaces:**
- Consumes: Task 5 `post_review`; read `_handle_*` patterns, `_with_api`, `_classify`/`_record_failure`, `claim_next` retry/backoff, `enqueue` (dedupe) in `app/worker.py` and `app/review/jobs.py`.
- Produces:
  - `_handle_post(session, claim, store, make_api, fetcher, token, settings)` registered as `_HANDLERS["post_review"]`: loads the revision from `payload["revision_id"]`, decodes `preview_hash` and `inline_ids` from the payload, runs `_with_api(make_api, token, lambda api: post_review(...))`. `PostRefused` → the job finishes **failed without retry** with `last_error` = the fixed category string (never retried: `write_disabled`, `preview_changed`, `superseded`, …). `GitHubAuthError` → failed, non-retryable, error `github: write permission missing` for 403 / `github: authentication failed` for 401 (distinguish by the exception text you defined in Task 1). `GitHubRateLimited`/`GitHubUnavailable` → normal retry with backoff (existing classification). Unknown job payload → no-op fail `bad payload`.
  - `POST /revisions/{revision_id}/review/post` body `{preview_hash: str, inline_finding_ids: list[UUID] = []}` (extra fields forbidden, ≤100 ids) → `202 {"queued": true, "job_id": ...}`; the endpoint itself recomputes the preview and returns **409** with fixed details when: `{"detail":"write disabled"}` (setting off), `{"detail":"preview changed"}` (hash mismatch), `{"detail":"not a github project"}`, `{"detail":"head moved"}` is **not** checked here (the job checks against GitHub); 404s like the other routes; dedupe key `f"post:{revision_id}:{preview_hash[:16]}"` so double-clicking the same approval queues one job (a duplicate returns 202 `{"queued": false}`).
  - `GET /revisions/{revision_id}/review/posted` → `{summary: {status, github_comment_id, posted_at} | null, inline: [{finding_id?, path, line, status, error}], last_job: {status, last_error, updated} | null}` (job found by the dedupe-key prefix `post:{revision_id}:`; newest first; no fingerprint exposure — map rows back to finding ids via the stored fingerprint).
  - `tests/conftest.py`: the Task 1 write guard stays; add an autouse stub so the worker's `post_review` is a stub by default (tests override it), mirroring how `review_revision`/`run_tools` are stubbed.
  - README section "Posting reviews to GitHub (Plan 3A)": the approval flow step by step with example calls (`GET draft`, `PUT draft`, `GET preview`, `POST post`, `GET posted`); the double lock (`GITHUB_WRITE_ENABLED=true` + preview hash); **token permission needed** (`Pull requests: Read and write`) and how failure shows; what is posted (one summary comment updated in place + inline comments limited to changed lines, always as a plain comment — never approve/request-changes); neutralisation rules (mentions, HTML, images, markers); idempotency semantics; that AI-written text is a draft the owner must read before approving; known limits (no editing of inline comments after posting, no GitHub App identity, no threading replies, summary shows only the newest posted revision, no posting for ZIP projects, live path UNVERIFIED until the owner runs the opt-in test).
- End-to-end test (`test_e2e_post.py`): API-driven flow with the fake GitHub API injected the way Plan 2B-2D injected fakes: build a ready revision with a stored review and findings (via fixtures), `GET draft` → `PUT draft` → `GET preview` (select two inline ids) → `POST post` with the returned hash → drain the worker with `run_one` → `GET posted` shows one summary + two inline posted; repeating `POST post` queues nothing new (`queued: false`); editing the draft and approving the new preview updates the same summary comment id and posts no duplicate inline; approving with the old hash gets 409 `preview changed` and no job; with `github_write_enabled` false → 409 `write disabled`; a `superseded` head makes the job fail non-retried with `superseded: head moved`-style fixed error and `GET posted` shows it.

- [ ] **Step 1: Write failing tests**: worker handler outcomes (success, each `PostRefused` category non-retried with its fixed error and attempts == 1, 403 → `github: write permission missing` non-retried, rate limit retried, bad payload); approve endpoint matrix (202, duplicate → `queued: false`, each 409, 422 on bad body/ids, 401, 404s); `posted` endpoint shapes; e2e as above.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** the full suite, expect PASS, no warnings. **Step 5: Commit** `feat: approve and post review job, posted status and docs`.

---

### Task 7: Opt-in live GitHub check (not run by implementers)

**Files:**
- Create: `tests/review/post/test_live_post.py`
- Modify: `backend/README.md` (one paragraph)

**Interfaces:** Consumes everything above. Produces tests skipped unless `os.environ.get("CG_LIVE_GITHUB_WRITE") == "1"` **and** `CG_LIVE_GITHUB_REPO` (`owner/name`) and `CG_LIVE_GITHUB_PR` (number) are set **and** `Settings().github_token` is present (read through `Settings`, never printed). **Implementers do not run these**; the report must say "UNVERIFIED live". The owner runs them once against a throwaway PR in a scratch repo.
- [ ] **Step 1: Write the live tests** (skipped by default): (1) `get_authenticated_login` returns a non-empty string; (2) posting a one-line test summary through `GitHubApi.create_issue_comment` then `update_issue_comment` on the scratch PR works and the comment body round-trips (marker included), then (cleanup is manual — document that the test leaves one comment and says which); (3) an inline comment on a line outside the PR diff produces `GitHubRejected` (422), not a crash; (4) writes without permission (a deliberately invalid token string assembled at runtime) map to `GitHubAuthError` (401). Document in the module docstring exactly what each test writes and that the owner must use a scratch repository.
- [ ] **Step 2: Run the normal suite** (live tests reported skipped; collection must not read the token or touch the network). **Step 3: Commit** `test: opt-in live github write checks`.

---

## Self-Review notes

- **Spec coverage:** §8b one summary comment updated in place (Task 5 step 4), inline comments not re-posted (step 5), draft text edited by the lead before posting (Tasks 3-4), skip nothing automatically (approval gates, Tasks 5-6), §8c "posted after the owner reviews them (no automatic posting by default)" (double lock), §4 no "safe" claims (Task 3 templates), GitHub suggestion blocks (deferred: we post `Suggested fix:` text; ```suggestion blocks need exact replacement lines and are a follow-up). Deferred: dashboard UI (3C), standards (3B), GitHub App identity, comment threading, deleting/withdrawing posted comments, posting for ZIP projects (no PR), auto-post mode.
- **Type consistency:** `InlineComment`/`IssueComment`/`GitHubRejected` (Task 1) used by Task 5; `Preview`/`InlineCandidate`/`preview_hash` (Task 3) used by Tasks 4-6; `PostedComment`/`ReviewDraft` (Task 2) by Tasks 3-6; `PostRefused` categories (Task 5) by Task 6; Settings fields defined once in Task 1.
- **Rulings made (mine, flag if wrong):** COMMENT-only reviews; one summary comment per PR updated in place; the owner's identity via the token; mentions always neutralised, even in the owner's own draft (simplest safe rule; revisit if the owner wants to @-mention); inline comments limited to in-diff medium+ tool findings and AI-suspected findings the owner ticks; per-comment fallback after a batch 422; preview hash binds the exact text so editing after preview needs a new approval; `github_write_enabled` is an environment setting, not per project.
- **Known limits carried:** the real GitHub write path is unverified until the opt-in live test is run with a token that has `Pull requests: write`; posted inline comments are never edited later; a newer push produces a new revision whose review must be approved separately.
