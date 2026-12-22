# Plan 3C — Dashboard UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local, single-user web dashboard where the owner reviews a developer's PR (recommendation, findings, editable draft change request, exact preview, approve posting to GitHub), manages standards (packs, rules, suggestions, project overrides) and projects.

**Architecture:** A Next.js (App Router, TypeScript) app in `frontend/` that never talks to the FastAPI backend from the browser. The browser only calls same-origin Next route handlers: a login/logout handler that keeps the backend JWT in an httpOnly cookie, and a proxy handler (`/api/backend/...`) that adds the bearer token and forwards an allow-listed set of paths to the backend. So the token is never readable by page scripts and no CORS is needed. One small backend addition: `GET /inbox`.

**Tech Stack:** Next.js 15 (App Router), React 19, TypeScript (strict), plain CSS (one global stylesheet + CSS modules where handy), Vitest + @testing-library/react + jsdom for tests. No UI kit, no state library, no data-fetching library (a ~40-line `useApi` hook).

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§8 "UI (minimal)", §8b output format: "Draft change-request text is shown in the dashboard for the lead to edit before posting", §8c localhost-only, simple password). Overview: `docs/superpowers/plans/2026-11-30-plan-3-overview.md`. Backend APIs: `backend/app/api/{projects,pulls,standards}.py`, `backend/app/auth.py`.

## Global Constraints

- Commits authored by `Rushi Shah <rushi29887@gmail.com>` with **no AI/co-author attribution lines**.
- Never read `backend/.env`, never run `start.ps1`, never modify `start.ps1` or `docker-compose.yml`. Never write to the dev database `codeguard` (backend tests use `_test` databases).
- The browser never sees the JWT: cookie `cg_token`, `HttpOnly; SameSite=Strict; Path=/`, `Secure` only when the request is https. No token in localStorage, URLs, props or logs.
- Backend base URL comes from env `BACKEND_URL` (default `http://127.0.0.1:8000`), read only in server code. The dashboard binds to localhost (`next dev -H 127.0.0.1 -p 3000`, same for `start`).
- All AI-generated text (`ai_summary`, `ai_change_request`, finding `title/description/why/suggested_fix/triage_note`, rule text suggested by AI) is **untrusted**: render only as React text nodes or inside `<pre>`; never `dangerouslySetInnerHTML`, never render as markdown/HTML, never use it in an `href`.
- Nothing is posted without the owner's explicit click on an Approve button that sends the `preview_hash` of the preview currently on screen. Posting is COMMENT-only (Plan 3A); the UI never offers approve/request-changes events.
- Proxy allow-list (first path segment): `projects`, `pulls`, `revisions`, `standards`, `snapshots`, `inbox`, `auth` (only `auth/me`). No other path is forwardable. Non-GET requests require header `x-cg-csrf: 1` and, when an `Origin` header is present, it must equal the request's own origin.
- Server-side error text shown to the user is the backend `detail` string only when it is a string; otherwise a fixed message. Never echo request bodies.
- Frontend tests: `npm test` (Vitest) from `frontend/`; type check `npx tsc --noEmit`; build `npm run build`. Backend tests keep using `.venv/Scripts/python -W error -m pytest -q tests` from `backend/` (never `pytest .`).

## Review Focus

- AI text containing `<script>`, `<img onerror>`, markdown links and `javascript:` URLs must display as literal text (review page summary, findings, draft preview, suggestions) — pinned in Tasks 7, 8, 10.
- Approving with a stale preview (draft edited/saved or head SHA changed since the preview was fetched) must be impossible from the UI and must show the backend's 409 detail if it still happens — Task 8.
- `write_enabled=false` from the preview: Approve is disabled with an explanation, nothing is sent — Task 8.
- Proxy abuse: `..`, encoded `%2e%2e`, `//`, backslashes, absolute URLs and non-allow-listed first segments are rejected before any network call — Task 3.
- Session expiry: a 401 from the backend through the proxy clears the cookie and sends the user to `/login` (no redirect loops, no blank pages) — Tasks 3, 4, 5.
- Empty and slow states: no projects, no PRs, revision still `pending`/`running`, review not generated yet (404 "no review yet"), zero findings, very long titles/paths — Tasks 6, 7.

---

## File Structure

```
backend/app/api/inbox.py                 GET /inbox
backend/tests/api/test_inbox_api.py
frontend/package.json, tsconfig.json, next.config.ts, vitest.config.ts, vitest.setup.ts, .gitignore
frontend/src/middleware.ts               redirect to /login without cookie
frontend/src/lib/config.ts               backendUrl(), COOKIE_NAME
frontend/src/lib/proxy.ts                pure helpers: validateProxyPath, buildTarget, csrfOk
frontend/src/lib/types.ts                API types (mirror backend schemas)
frontend/src/lib/api.ts                  ApiError + typed client over fetch('/api/backend/...')
frontend/src/lib/useApi.ts               useApi(fn, deps) -> {data, error, loading, reload}
frontend/src/app/api/auth/login/route.ts, logout/route.ts
frontend/src/app/api/backend/[...path]/route.ts
frontend/src/app/layout.tsx, globals.css, page.tsx (inbox), login/page.tsx
frontend/src/app/pulls/[pullId]/page.tsx            review page
frontend/src/app/projects/page.tsx
frontend/src/app/standards/page.tsx
frontend/src/components/{Shell,Badge,ErrorBox,Findings,DraftPanel,PreviewPanel,PostedStatus,RuleTable,RuleForm,PackList,Suggestions}.tsx
frontend/tests/**                        mirrors src
frontend/README.md
```

---

### Task 1: Backend `GET /inbox`

**Files:**
- Create: `backend/app/api/inbox.py`, `backend/tests/api/test_inbox_api.py`
- Modify: `backend/app/main.py` (include router)

**Interfaces:**
- Consumes: models `PullRequest`, `PullRequestRevision`, `Review`, `ReviewDraft`, `PostedComment`, `Project`; `get_or_create_default_org`; `require_user`; helper pattern of `list_pulls` (join revision on `head_sha == latest_head_sha`).
- Produces: `GET /inbox` (auth required) → `list[InboxItemOut]`, where `InboxItemOut` = `{pull_id: uuid, project_id: uuid, project_name: str, number: int, title: str, author: str, draft: bool, html_url: str, latest_head_sha: str, revision_id: uuid|null, revision_status: str|null, recommendation: str|null, risk_level: str|null, ai_status: str|null, has_draft: bool, posted: bool}`. Only `state == "open"` PRs of projects with `review_enabled`; ordered by recommendation severity (`request_changes`, `review_carefully`, `no_blocking_issues_found`, null) then `updated_at` desc then id; capped at 200 rows. `posted` = a `PostedComment` with `status == "posted"` exists for that pull request and head SHA (use the same head-SHA column the poster stores; read `PostedComment` to find it).

- [ ] **Step 1: Write failing tests** in `test_inbox_api.py` (real `_test` DB, existing API-test fixtures): 401 without token; empty list when nothing; an open PR with a Review row (`request_changes`, risk `high`) and a saved `ReviewDraft` returns `recommendation="request_changes"`, `has_draft=True`, `posted=False`; closed PRs and projects with `review_enabled=False` excluded; ordering puts `request_changes` before `no_blocking_issues_found` before no review; a PR with no revision yet returns nulls; a posted summary for the head SHA gives `posted=True`; another org's PR never appears.
- [ ] **Step 2: Run** `.venv/Scripts/python -W error -m pytest -q tests/api/test_inbox_api.py` → FAIL (404 route).
- [ ] **Step 3: Implement** `router = APIRouter(tags=["inbox"], dependencies=[Depends(require_user)])` and `inbox(session) -> list[InboxItemOut]` in `inbox.py` using a single joined query (no per-row queries; assert ≤ 3 queries in a test); mount in `main.py`.
- [ ] **Step 4: Run** the new tests and the full backend suite → PASS.
- [ ] **Step 5: Commit** `feat: inbox endpoint`.

---

### Task 2: Frontend scaffold, test harness, types

**Files:**
- Create: everything under `frontend/` listed above except routes/pages/components; `frontend/src/lib/{config,types}.ts`, `frontend/src/app/layout.tsx`, `globals.css`.
- Modify: repo `.gitignore` (add `frontend/node_modules`, `frontend/.next`).

**Interfaces:**
- Produces: `COOKIE_NAME = "cg_token"`; `backendUrl(): string` (env `BACKEND_URL` or `http://127.0.0.1:8000`, trailing slash stripped); `types.ts` exporting `Project, InboxItem, PullSummary, PullDetail, Revision, ChangedFile, Analysis, Finding, FindingsPage, Review, ToolRun, Draft, Preview, InlineItem, PostedStatus, Rule, PackSummary, PackRecommendation, QueuedResult` with fields exactly as the backend schemas in `pulls.py`, `projects.py`, `standards.py`, `inbox.py` (read them; use `string` for uuids/datetimes, union types for known enums: severity `critical|high|medium|low|info`, recommendation `request_changes|review_carefully|no_blocking_issues_found`, finding source `tool_confirmed|ai_suspected`).

- [ ] **Step 1: Scaffold by hand** (no `create-next-app` network prompts): `package.json` scripts `dev` (`next dev -H 127.0.0.1 -p 3000`), `start`, `build`, `test` (`vitest run`), `typecheck` (`tsc --noEmit`); pin exact versions of `next`, `react`, `react-dom`, `typescript`, `vitest`, `@vitejs/plugin-react`, `@testing-library/react`, `@testing-library/jest-dom`, `jsdom`; `npm install`; `tsconfig` strict with `@/*` → `src/*`.
- [ ] **Step 2: Write failing test** `tests/lib/config.test.ts`: `backendUrl()` default, strips trailing slash, honours env.
- [ ] **Step 3: Implement** `config.ts`, `types.ts`, minimal `layout.tsx` + `globals.css` (system font, neutral palette, severity colours as CSS variables, `.badge` classes).
- [ ] **Step 4: Run** `npm test`, `npx tsc --noEmit`, `npm run build` → PASS.
- [ ] **Step 5: Commit** `feat: dashboard scaffold`.

---

### Task 3: Auth routes, proxy and middleware

**Files:**
- Create: `src/lib/proxy.ts`, `src/app/api/auth/login/route.ts`, `src/app/api/auth/logout/route.ts`, `src/app/api/backend/[...path]/route.ts`, `src/middleware.ts`
- Test: `tests/lib/proxy.test.ts`, `tests/routes/auth.test.ts`, `tests/routes/proxy.test.ts`

**Interfaces:**
- Produces in `proxy.ts`: `validateProxyPath(segments: string[]): string | null` (returns the safe joined path or null; rejects empty, `.`/`..`, any segment containing `/`, `\`, `%`, `:`, control chars or null bytes, first segment not in the allow-list, `auth` unless exactly `["auth","me"]`); `csrfOk(method: string, headers: Headers, ownOrigin: string): boolean` (GET/HEAD always ok; others need `x-cg-csrf: 1` and matching Origin if present); `buildTarget(base: string, path: string, search: string): string`.
- Login route: `POST /api/auth/login` body `{password}` → forwards to backend `/auth/login`; on 200 sets the cookie (maxAge from the JWT `exp` if decodable else 8h) and returns `{ok:true}` (token never in the body); on 401 returns 401 `{detail:"Invalid password"}`; on 503 passes the backend's fixed detail; network failure → 502 `{detail:"Backend unreachable"}`. Requires CSRF header. Logout: `POST /api/auth/logout` clears the cookie.
- Proxy route handlers `GET/POST/PUT/PATCH/DELETE`: validate path + CSRF, require cookie (else 401), forward method, query string, body (streamed) and only `content-type`/`accept` headers with `Authorization: Bearer <cookie>`, never forward `cookie`/`host`; return the backend status, body and `content-type`; backend 401 → delete cookie in the response; backend unreachable → 502 `{detail:"Backend unreachable"}`; 15 s timeout (504).
- Middleware: paths other than `/login`, `/api/*`, `/_next/*`, `/favicon.ico` redirect to `/login` when the cookie is absent.

- [ ] **Step 1: Write failing tests**: `validateProxyPath` table (ok: `["projects"]`, `["revisions","<uuid>","review","preview"]`, `["auth","me"]`; null: `[".."]`, `["projects","..","x"]`, `["projects%2e%2e"]`, `["a/b"]`, `["http:","evil"]`, `["auth","login"]`, `["admin"]`, `[]`, `["standards","\\x"]`); `csrfOk` table; login route with a mocked `fetch` (sets httpOnly SameSite=Strict cookie, body has no token, 401/503/network cases); proxy route with mocked `fetch`: adds Authorization from cookie, strips inbound cookie header, passes status/body, 401 clears cookie, missing cookie → 401 without calling fetch, bad path → 400 without calling fetch, missing CSRF header on POST → 403 without calling fetch.
- [ ] **Step 2: Run** `npm test` → FAIL.
- [ ] **Step 3: Implement** per the interfaces above; use `NextRequest`/`NextResponse`, `cookies()` from `next/headers`; keep helpers pure in `proxy.ts`.
- [ ] **Step 4: Run** `npm test`, `npx tsc --noEmit` → PASS.
- [ ] **Step 5: Commit** `feat: dashboard auth and backend proxy`.

---

### Task 4: Typed API client and `useApi`

**Files:**
- Create: `src/lib/api.ts`, `src/lib/useApi.ts`; Test: `tests/lib/api.test.ts`, `tests/lib/useApi.test.tsx`

**Interfaces:**
- Produces: `class ApiError extends Error { status: number; detail: string }`; `request<T>(method, path, body?): Promise<T>` (always sends `x-cg-csrf: 1`, JSON bodies, `credentials: "same-origin"`; on 401 navigates `window.location.assign("/login")` once and throws; non-2xx → `ApiError` with string `detail` or fixed `"Request failed"`; 204 → `undefined`). Client object `api` with one function per endpoint the pages use, e.g. `api.inbox(): Promise<InboxItem[]>`, `api.projects()`, `api.createProject(body)`, `api.setReviewEnabled(id, bool)`, `api.poll(id)`, `api.pulls(projectId)`, `api.pull(id)`, `api.files(revId)`, `api.analysis(revId)`, `api.findings(revId, {inDiff, severity, source, limit, offset})`, `api.review(revId)`, `api.toolRuns(revId)`, `api.draft(revId)`, `api.saveDraft(revId, body)`, `api.preview(revId)`, `api.approve(revId, {preview_hash, inline_finding_ids})`, `api.posted(revId)`, standards: `api.packs()`, `api.adoptPack(id)`, `api.rules({projectId, include, status, kind})`, `api.createRule`, `api.updateRule`, `api.patchRule`, `api.deleteRule`, `api.validateRule`, `api.acceptRule`, `api.rejectRule`, `api.override(projectId, body)`, `api.recommendations(projectId)`, `api.suggest(projectId)`. Query values are `encodeURIComponent`-encoded; path ids are validated as UUID-shaped (`/^[0-9a-f-]{36}$/i`) before use, else throw `ApiError(400,"Invalid id")`.
- `useApi<T>(fn: () => Promise<T>, deps: unknown[]): {data: T|undefined; error: ApiError|undefined; loading: boolean; reload: () => void}`; ignores results of superseded calls (no state update after unmount or after deps change).

- [ ] **Step 1: Write failing tests**: `request` sends the CSRF header and parses JSON; maps `{detail:"x"}` to `ApiError.detail==="x"`; non-string detail → `"Request failed"`; 401 triggers the single redirect; 204 returns undefined; `api.findings` builds the exact query string (`in_diff=all&severity=high&limit=50`) and encodes values; a non-UUID id throws before `fetch`; `useApi` returns data, exposes errors, ignores a stale response when deps change, `reload` refetches.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: dashboard api client`.

---

### Task 5: App shell and login page

**Files:**
- Create: `src/components/{Shell,ErrorBox,Badge}.tsx`, `src/app/login/page.tsx`; modify `src/app/layout.tsx`
- Test: `tests/components/login.test.tsx`, `tests/components/shell.test.tsx`

**Interfaces:**
- Produces: `<Shell>` (header nav: Inbox `/`, Projects `/projects`, Standards `/standards`, Sign out button → `POST /api/auth/login`'s sibling `/api/auth/logout` then `/login`); `<ErrorBox error={ApiError|Error|undefined}/>` (role="alert"); `<Badge kind="recommendation"|"severity"|"risk"|"status" value={string}/>` maps values to CSS classes and human labels (`request_changes` → "Request changes", `review_carefully` → "Review carefully", `no_blocking_issues_found` → "No blocking issues found"; unknown values render as plain text with a neutral class). The login page is outside `<Shell>`.

- [ ] **Step 1: Write failing tests**: login form posts `{password}` through `fetch` with the CSRF header and navigates to `/` on `{ok:true}`; shows "Invalid password" on 401; disables the button while submitting; password field is `type="password"` with `autocomplete="current-password"`; Badge maps known values and renders an unknown value as text only (no HTML interpretation); Shell sign-out calls logout then navigates.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** `feat: dashboard shell and login`.

---

### Task 6: Inbox page

**Files:**
- Create: `src/app/page.tsx`, `src/components/InboxTable.tsx`; Test: `tests/components/inbox.test.tsx`

**Interfaces:**
- Consumes: `api.inbox()`, `api.projects()`, `Badge`, `ErrorBox`, `useApi`.
- Produces: the home page. Table rows: project, `#number title` (link to `/pulls/{pull_id}`), author, recommendation badge (or "Not reviewed yet" / revision status badge when `recommendation` is null), risk badge, "Draft saved" / "Posted" markers. A "Refresh" button reloads; a "Poll now" button appears per project only when the project is a GitHub project with review enabled (calls `api.poll`, shows "Queued"). Empty states: no projects → link to `/projects`; projects but no open PRs → "No open pull requests". Titles/authors are rendered as text; long titles truncate with CSS and keep the full text in `title`.

- [ ] **Step 1: Write failing tests** with a mocked client: rows render in given order; a PR with `<img src=x onerror=alert(1)>` as title shows literal text and no `img` element; null recommendation shows the revision status; empty states; poll button calls `api.poll` once and shows "Queued"; an `ApiError` renders in the alert box.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** `feat: inbox page`.

---

### Task 7: Review page (read-only parts)

**Files:**
- Create: `src/app/pulls/[pullId]/page.tsx`, `src/components/{Findings,ReviewHeader,FilesList}.tsx`
- Test: `tests/components/review-page.test.tsx`, `tests/components/findings.test.tsx`

**Interfaces:**
- Consumes: `api.pull`, `api.review`, `api.analysis`, `api.findings`, `api.files`, `api.toolRuns`.
- Produces: page for `/pulls/{pullId}`: loads the PR, picks the revision whose `head_sha == latest_head_sha` (a revision selector lists older ones), then loads review/analysis/findings/tool runs/files for that revision. `ReviewHeader`: PR title/number/author, link to `html_url` (only when it starts with `https://github.com/`), recommendation badge with the `recommendation_reasons` list, risk badge and `risk_reasons`, banner "Some inputs were incomplete" when `inputs_incomplete`, banner for `ai_status != "ok"` showing a fixed text per status plus `ai_error` as text. `ai_summary` shown in a labelled box "AI summary (AI-generated, may be wrong)". `Findings`: filter controls (in diff only / all, severity, source), grouped list sorted as the backend returns; each finding shows severity badge, source badge ("Tool-confirmed" / "AI-suspected"), `path:start_line`, title, description, snippet in `<pre>`, why, suggested fix in `<pre>`, triage badge (`likely_false_positive` shown muted but never hidden); pagination via `limit`/`offset` ("Load more"). `FilesList`: changed files with +/- counts. Missing review (404 `no review yet`) shows "Review not generated yet" with the revision status; revision `error` shown as text. States for `pending`/`running` revisions show a "Reload" button.

- [ ] **Step 1: Write failing tests**: header renders recommendation, reasons and risk; a finding whose `title`, `description`, `snippet`, `suggested_fix` and `triage_note` contain `<script>alert(1)</script>` and a `javascript:` markdown link renders literally with no `script` element and no anchor created from AI text; `html_url` not starting with `https://github.com/` renders no link; changing the severity filter calls `api.findings` with the right args and resets the offset; "Load more" appends; `likely_false_positive` is rendered (not hidden) with a muted class; 404 "no review yet" state; `inputs_incomplete` banner; zero findings message.
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** `feat: review page`.

---

### Task 8: Draft editor, preview and approve posting

**Files:**
- Create: `src/components/{DraftPanel,PreviewPanel,PostedStatus}.tsx`; modify the review page to mount them
- Test: `tests/components/draft-preview.test.tsx`, `tests/components/posting.test.tsx`

**Interfaces:**
- Consumes: `api.draft`, `api.saveDraft`, `api.preview`, `api.approve`, `api.posted`.
- Produces:
  - `DraftPanel({revisionId, onSaved})`: textarea prefilled from `api.draft` (shows "Default text" note when `is_default`), "Save draft" calls `api.saveDraft`; disabled while saving; empty body blocked client-side with the backend's rule (non-empty, ≤ the backend max shown from a constant `DRAFT_MAX_CHARS = 20000` — read the real value from `backend/app/api/pulls.py` and use it); unsaved-changes indicator; saving calls `onSaved()`.
  - `PreviewPanel({revisionId, refreshKey})`: loads `api.preview` on mount and whenever `refreshKey` changes; shows `summary_body` in `<pre>` (exact text that will be posted), the `head_sha`, `warnings` list, and the inline comment list with one checkbox per `eligible` item (initially `selected` as the backend says; ineligible items listed disabled with `reason`). The Approve button is enabled only when: `write_enabled` is true, the draft has no unsaved changes, and the preview is not loading. It sends `api.approve(revisionId, {preview_hash, inline_finding_ids})` using exactly the hash and the checked ids of the preview on screen. A confirm step ("Post this exact preview to GitHub as a comment?") shows `head_sha` first 7 chars and the number of inline comments before the request. When `write_enabled` is false it shows "Posting is disabled on the server (GITHUB_WRITE_ENABLED)" and no button. A 409/422 response shows the backend `detail` and forces a preview reload.
  - `PostedStatus({revisionId})`: after a successful approve (202) polls `api.posted` every 3 s (max 40 polls, stops on terminal `last_job.status` of `done`/`failed`/`interrupted` — use the real status strings from `backend/app/review/jobs.py`) and shows summary status, per-inline status/errors and `last_job.last_error` as text; also shown on page load if something was already posted.

- [ ] **Step 1: Write failing tests**: save sends the exact body and triggers preview refresh (`refreshKey` increments); unsaved edits disable Approve with an explanation; Approve sends the displayed `preview_hash` and only the checked ids; unchecking an inline item removes its id; ineligible items cannot be checked; `write_enabled=false` shows the notice and no Approve button; the confirm step must be accepted before `api.approve` is called (declining sends nothing); a 409 shows its detail and reloads the preview; the preview `summary_body` containing `<img src=x onerror=1>` renders as literal text; a hash change after reload means the next Approve uses the new hash (never the old one); `PostedStatus` stops polling on a terminal status and on unmount (fake timers).
- [ ] **Step 2–4:** run (FAIL), implement, run (PASS). **Step 5: Commit** `feat: draft editing, preview and approve posting`.

---

### Task 9: Projects page

**Files:**
- Create: `src/app/projects/page.tsx`, `src/components/ProjectForm.tsx`; Test: `tests/components/projects.test.tsx`

**Interfaces:**
- Consumes: `api.projects`, `api.createProject`, `api.setReviewEnabled`, `api.poll`.
- Produces: list of projects (name, source type, repo, privacy-mode badge `full_ai`/`tools_only` with a one-line explanation, review on/off switch for GitHub projects, "Poll now"), and an "Add GitHub project" form (`name`, `owner/repo` validated client-side with the same regex as the backend `[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+`, privacy mode select defaulting to `full_ai`). ZIP upload and whole-codebase scans are out of scope (Plan 4). A link per project to `/standards?project={id}`.

- [ ] **Step 1: Write failing tests**: valid form posts `{name, source_type:"github", github_repo, privacy_mode}` and adds the row; invalid repo (`a/../b`, `a b/c`, missing slash) is blocked with a message and sends nothing; backend 4xx detail shown; toggle calls `setReviewEnabled` and reflects the response; ZIP projects show no toggle/poll; empty state.
- [ ] **Step 2–4**, **Step 5: Commit** `feat: projects page`.

---

### Task 10: Standards page — packs and rules

**Files:**
- Create: `src/app/standards/page.tsx`, `src/components/{PackList,RuleTable,RuleForm}.tsx`; Test: `tests/components/standards-rules.test.tsx`

**Interfaces:**
- Consumes: `api.packs`, `api.adoptPack`, `api.rules`, `api.patchRule`, `api.deleteRule`, `api.createRule`, `api.validateRule`, `api.override`.
- Produces: `/standards` (scope selector: "Organisation" or a project via `?project=`):
  - `PackList`: packs with title, ecosystem, `rule_count`/`executable_count`, "Adopt" button → shows `created`/`skipped` result; adopting is explicit and never automatic.
  - `RuleTable`: org scope lists `api.rules({status:"active"})`; project scope lists `api.rules({projectId, include:"effective"})` with a "from organisation"/"project override" marker (`scope`). Columns: key, title, kind (executable/guidance), ecosystem, severity (inline select → `patchRule`), enabled toggle (`patchRule`), delete (confirm). In project scope, changing severity/enabled of an org rule calls `api.override(projectId, {key, severity?, enabled?})`; on 409 shows the detail.
  - `RuleForm`: create a rule (key, title, kind, ecosystem, severity, guidance text or Semgrep YAML in a monospace textarea) with a "Validate" button calling `api.validateRule` and showing the canonical YAML result or the backend's fixed error text; limits shown from constants matching the backend (`key 64, title 120, guidance 1500, yaml 8000`) and enforced client-side.
  - Rule titles/guidance render as text only.

- [ ] **Step 1: Write failing tests**: adopt shows counts; org scope severity change sends `patchRule(id,{severity})`; project scope change on an org rule sends `override` with the key; delete requires confirmation; form blocks over-limit fields and sends nothing; validate shows canonical YAML or the error; a rule whose title is `<script>x</script>` renders literally; effective-rule markers render.
- [ ] **Step 2–4**, **Step 5: Commit** `feat: standards packs and rules`.

---

### Task 11: Standards — suggestions

**Files:**
- Create: `src/components/Suggestions.tsx`; modify the standards page; Test: `tests/components/suggestions.test.tsx`

**Interfaces:**
- Consumes: `api.recommendations`, `api.suggest`, `api.rules({status:"suggested"})`, `api.acceptRule`, `api.rejectRule`, `api.adoptPack`.
- Produces (project scope only): "Recommended packs" from `api.recommendations(projectId)` with Adopt buttons (reason shown); "Draft rules from this codebase" button → `api.suggest(projectId)` showing "Queued"; on 409 shows the fixed reason from `detail` (e.g. "privacy mode", "no source files", "too many pending suggestions"); a list of `suggested` rules (key, title, severity, guidance text, marked "AI-drafted — guidance only, disabled until you accept") with Accept/Reject; accept 409 `key exists at org level` shown as text; list refreshes after each action and every 5 s while a suggest job was just queued (max 24 refreshes). Suggested text is untrusted: text nodes only.

- [ ] **Step 1: Write failing tests**: recommendations render and adopt; suggest queued state and 409 detail display; accept/reject call the right endpoints and remove the row; accept conflict message shown and row stays; AI-drafted guidance containing HTML renders literally; polling stops after 24 refreshes and on unmount.
- [ ] **Step 2–4**, **Step 5: Commit** `feat: standards suggestions`.

---

### Task 12: Docs and end-to-end smoke

**Files:**
- Create: `frontend/README.md`, `frontend/tests/e2e-smoke.test.ts`; modify `backend/README.md` (short "Dashboard" pointer)

**Interfaces:** consumes everything above.

- [ ] **Step 1: Write failing smoke test** `e2e-smoke.test.ts`: starts a tiny in-process fake backend (Node `http` server on an ephemeral port) implementing `/auth/login`, `/auth/me`, `/inbox`, `/projects`; calls the login and proxy route handlers directly with `BACKEND_URL` pointing at it: login sets the cookie, a proxied `/api/backend/inbox` returns the fake data with the Authorization header the fake saw equal to the issued token, a request without the cookie gets 401 without reaching the fake, and a traversal path never reaches the fake (fake records every request).
- [ ] **Step 2–3:** run (FAIL), then fix any gaps. Write `frontend/README.md`: how to run (`cd frontend && npm install && npm run dev`; backend on 8000 first), env `BACKEND_URL`, the cookie/proxy security model, screens, the posting safety rules (preview hash, `GITHUB_WRITE_ENABLED`), what is not included (ZIP upload UI, whole-codebase scans, multi-user). Add a short pointer section in `backend/README.md`.
- [ ] **Step 4: Run** `npm test`, `npx tsc --noEmit`, `npm run build`, and the full backend suite → all PASS.
- [ ] **Step 5: Commit** `docs: dashboard guide and smoke test`.

---

## Self-review notes

- Spec coverage (§8 UI): projects (T9), PR reviews (T6, T7, T8), standards editor (T10, T11), settings (privacy mode and review toggle in T9; GitHub write switch is server config, surfaced read-only via `write_enabled` in T8), single login (T3, T5). "Scan reports" belong to Plan 4. Draft shown for editing before posting (T8).
- Decisions I made (flag if wrong): inbox endpoint added to the backend (the existing API has no cross-project PR list); token in httpOnly cookie behind a proxy; no UI library; ZIP upload UI deferred.
