# Plan 4 — Whole-Codebase Scan and Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the owner scan any stored snapshot (GitHub or ZIP) end to end — sandboxed tools over the whole tree, a bounded AI pass over the riskiest files, and a report with scan gaps and proposed fixes — from the dashboard, which also gains ZIP upload / GitHub snapshot actions.

**Architecture:** A scan is its own record (`scans`, `scan_tool_runs`, `scan_findings`) run by the existing worker as two jobs: `scan_tools` (the sandboxed tools, whole tree, no diff) then `scan_report` (hotspot ranking + one bounded AI call, never re-claimed after a lost lease). The tool runner's snapshot-level core is factored out so PR revisions and scans share it. The report is assembled at read time by `app/api/scans.py`; the dashboard adds `/scans` and `/scans/[scanId]` and extends the Projects page.

**Tech Stack:** Python 3.12/FastAPI/SQLAlchemy/Alembic/Postgres (existing); Next.js 15 App Router + React 19 + TS strict + Vitest (existing, no new dependencies).

**Spec:** `docs/superpowers/specs/2026-12-22-plan-4-codebase-scan-design.md` (parent: `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md`).

## Global Constraints

- Everything downstream reads snapshots only; never execute scanned code. ZIP limits unchanged: 200 MB, 50,000 entries.
- `tools_only` projects: no AI call, ever (checked before the provider factory is called). Blank `ai_provider` → `disabled`; monthly cap `ai_monthly_token_cap` (5,000,000) → `budget_exceeded`.
- AI input is untrusted-data framed (per-run random boundary like `app.review.ai.context._Sanitizer`) and redacted with `app.review.ai.context.redact_text`; lines a secret tool flagged are never sent, stored in a non-secret tool's snippet, reported or exported.
- AI output is untrusted: validated against what was shown; stored text passes the `_Sanitizer`; the UI renders plain React text/`<pre>` only (no `dangerouslySetInnerHTML`); links only to `https://github.com/`-prefixed URLs.
- Findings always carry file/line/snippet evidence. Fixes are text suggestions only; nothing is pushed or posted.
- Defaults: top findings 20; AI hotspot files 15; AI total input ≤ `ai_max_input_chars` (120,000), per file ≤ 12,000 chars; per-tool stored findings for scans 2,000 (`scan_max_findings_per_tool`).
- Tests: no real network/AI/GitHub/Docker calls (autouse guards exist; use fake `run` callables and fake providers); fake secrets assembled at runtime; DB tests use `_test` databases only; never run `pytest .`. Commands: `cd backend && .venv/Scripts/python -W error -m pytest -q tests` (Postgres 127.0.0.1:5433; `docker start codeguard-postgres-1` if DB tests time out); `cd frontend && npm test && npx tsc --noEmit && npm run build`.
- Never read/touch `backend/.env`, never run `start.ps1`, never modify `start.ps1` or `docker-compose.yml`, never write to the dev database `codeguard`.
- Commits authored by Rushi Shah <rushi29887@gmail.com>, no AI/co-author attribution lines.
- Existing PR-review behaviour and tests must not change (the full backend suite stays green: 3463 passed before this plan).

## Review Focus

Input classes the spec implies but no obvious task test would exercise; each is pinned by a test in the owning task:

1. A 50k-file ZIP or one huge file: scan completes partially with gaps, memory bounded (T3: file-size gap + findings-cap gap; T4: index file limit gap).
2. Empty snapshot / no scannable language: `ready` scan, zero findings, explicit "nothing scannable" gap (T3).
3. Duplicate or crashed scan: second `POST /scans` for a snapshot with an active scan → 409; a stale `scan_tools` lease is re-claimed and rewrites cleanly; a stale `scan_report` is failed `interrupted`, never re-run (T3, T4, T5).
4. Snippets with credentials / prompt-injection text: redacted before the AI, boundary-framed, plain text in UI and Markdown export (T4, T5, T8).
5. Odd path names (unicode, very long, `|`/backticks/newlines, `..`-looking) in the report, filters and export (T5, T8).
6. Large upload through the dashboard proxy (> Next's 10 MB middleware body buffer): the file arrives intact (T6, T9).

---

### Task 1: Scan tables, migration, settings

**Files:**
- Modify: `backend/app/models.py` (add models; extend `ck_jobs_kind`; add `LlmUsage.scan_id`), `backend/app/config.py`
- Create: `backend/alembic/versions/<rev>_scans.py` (follow the newest existing migration's style and `down_revision`)
- Test: `backend/tests/test_models_scan.py`, extend the existing migration test module if one asserts the schema/job kinds (grep `ck_jobs_kind` in `backend/tests`)

**Interfaces:**
- Produces (all `_Common`: `id`, `organization_id`, `created_at`):
  - `Scan(project_id FK projects, snapshot_id FK snapshots, status: 'queued'|'running'|'ready'|'failed' default 'queued', error: str|None (≤255), started_at, finished_at: datetime|None, ai_status: str default 'pending' (pending|done|skipped_privacy|disabled|budget_exceeded|unavailable|failed), ai_error: str|None, ai_model: str|None, ai_summary: Text|None, input_tokens: int=0, output_tokens: int=0, gaps: JSON list default [], stats: JSON dict default {})`; index on `(project_id, created_at)`; CHECK constraints for `status`.
  - `ScanToolRun(scan_id FK, tool, status in ('ok','unavailable','timeout','failed','output_too_large'), version, duration_ms, findings_total, findings_stored, error)`; unique `(scan_id, tool)`.
  - `ScanFinding(scan_id FK, tool, rule_id, severity, confidence, source, title, description, path, start_line, end_line, snippet, why, suggested_fix, fingerprint, triage, triage_note, hotspot_rank: int|None)` — same column types and CHECK constraints as `Finding` minus `in_diff`; unique `(scan_id, fingerprint)`; index on `(scan_id, severity)`.
  - `LlmUsage.scan_id: UUID|None FK scans` (nullable).
  - `Job` kind CHECK gains `'scan_tools'`, `'scan_report'`.
  - Settings: `scan_max_findings_per_tool: int = 2000`, `scan_top_findings: int = 20`, `scan_ai_max_files: int = 15`, `scan_ai_max_file_chars: int = 12_000`.

- [ ] **Step 1: Write failing tests** (`test_models_scan.py`): inserting a `Scan` with defaults gives status `queued`, ai_status `pending`, `gaps == []`; a bad `status` or `severity` violates its CHECK (IntegrityError); duplicate `(scan_id, fingerprint)` and `(scan_id, tool)` violate uniqueness; a `Job(kind="scan_tools")` and `Job(kind="scan_report")` insert, `Job(kind="nope")` fails; `LlmUsage(scan_id=None, revision_id=None)` inserts.
- [ ] **Step 2:** Run `pytest tests/test_models_scan.py -q`; expect FAIL (models missing).
- [ ] **Step 3:** Implement the models and settings; write the Alembic migration (create three tables, add `llm_usage.scan_id`, drop and recreate `ck_jobs_kind`); `downgrade` reverses it. Verify `alembic upgrade head` / `downgrade -1` on a scratch DB whose name ends `_test` only.
- [ ] **Step 4:** Run the new tests plus the full backend suite; all pass.
- [ ] **Step 5:** Commit `feat: scan tables, migration and settings`.

---

### Task 2: Factor the snapshot-level tool core out of `run_tools`

**Files:**
- Modify: `backend/app/review/tools/runner.py`
- Test: `backend/tests/review/tools/test_runner_snapshot.py` (create); all existing runner tests stay unchanged and green

**Interfaces:**
- Produces in `runner.py`:
  ```python
  @dataclass(frozen=True)
  class SnapshotFinding:
      finding: ToolFinding        # validated, bounded, snippet already redacted
      fingerprint: str

  @dataclass(frozen=True)
  class SnapshotToolResult:
      tool: str
      status: str                 # ok|unavailable|timeout|failed|output_too_large
      duration_ms: int
      error: str | None           # fixed strings only (same notes as ToolRun.error)
      findings_total: int         # after dedupe, before the cap
      findings: list[SnapshotFinding]
      scan_gaps: int | None       # files the tool reported as not fully scanned (None unknown)

  def run_tools_on_snapshot(
      session: Session, store: SnapshotStore, snapshot_id: uuid.UUID, project: Project,
      settings: Settings, *, max_findings_per_tool: int | None = None,
      adapters: Sequence[ToolAdapter] | None = None,
      run: Callable[[ContainerSpec, Settings], ContainerResult] = run_container,
      clock: Callable[[], float] = time.monotonic,
  ) -> list[SnapshotToolResult]
  ```
  Behaviour = today's `run_tools` minus everything revision-specific: no changed ranges (`in_diff` ignored), secret lines come only from this run's secret-tool findings, standards written with `write_standards_dir(session, project, parent, settings=settings, snapshot_id=snapshot_id)` (same overlap/`ValueError` handling and `finally` cleanup), cap = `max_findings_per_tool or settings.max_findings_per_tool`, never touches the database tables of findings/tool runs. `run_tools` is rewritten to call a shared private core and keep persisting exactly as before.

- [ ] **Step 1: Write failing tests** with a fake `run` callable and fake adapters (follow the existing runner tests' fakes): findings on a snapshot come back validated with lines clamped; a secret finding's line is replaced by `SECRET_LINE_MARKER` in another tool's snippet; a finding on a missing path is dropped; `max_findings_per_tool=2` keeps 2 and reports `findings_total=3`; a timeout tool yields `status="timeout"` with the fixed error; the standards directory is removed afterwards even when a tool raises `ValueError`; nothing is written to `findings`/`tool_runs`.
- [ ] **Step 2:** Run; expect FAIL (function missing).
- [ ] **Step 3:** Refactor: move the load/prepare/run/collect sequence into the shared core; generalize `_write_standards` to take `(session, store, project, snapshot_id, settings)`; keep `_store` for revisions. Do not change any existing function's behaviour or log lines.
- [ ] **Step 4:** Run the whole `tests/review` directory then the full suite: unchanged results plus the new tests pass.
- [ ] **Step 5:** Commit `refactor: snapshot-level tool core shared by reviews and scans`.

---

### Task 3: Scan tools stage, gaps, `scan_tools` job

**Files:**
- Create: `backend/app/scan/__init__.py`, `backend/app/scan/tools_stage.py`, `backend/app/scan/gaps.py`
- Modify: `backend/app/worker.py` (handler, `_HANDLERS`, failure handling), `backend/app/review/jobs.py` (no change expected besides constants)
- Test: `backend/tests/scan/test_tools_stage.py`, `backend/tests/scan/test_gaps.py`, `backend/tests/test_worker_scan.py`

**Interfaces:**
- Consumes: `run_tools_on_snapshot` (T2), models (T1), `jobs.enqueue`.
- Produces:
  ```python
  # gaps.py — each gap: {"kind": str, "count": int, "detail": str, "examples": list[str]}  (≤5 examples, paths bounded to 200 chars)
  GAP_KINDS = ("file_too_large", "binary_skipped", "tool_not_run", "tool_partial",
               "findings_capped", "nothing_scannable", "index_limit", "ai_not_run", "ai_partial")
  SEMGREP_MAX_BYTES = 1_000_000
  def compute_tool_gaps(files: list[tuple[str, int, bool]], results: list[SnapshotToolResult],
                        cap: int) -> list[dict]
  # tools_stage.py
  def run_scan_tools(session: Session, store: SnapshotStore, scan: Scan, settings: Settings,
                     *, run=run_container, clock=time.monotonic) -> None   # flushes, never commits
  def enqueue_scan(session: Session, scan: Scan) -> Job | None   # kind "scan_tools", dedupe_key str(scan.id), payload {"scan_id": str}
  ```
  `run_scan_tools`: loads project/snapshot (org-checked), sets `scan.status="running"`, `started_at`; deletes any previous `ScanToolRun`/`ScanFinding` rows of this scan (idempotent re-claim); calls `run_tools_on_snapshot(..., max_findings_per_tool=settings.scan_max_findings_per_tool)`; stores `ScanToolRun` + `ScanFinding` (`source="tool_confirmed"`, `triage=None`, `hotspot_rank=None`); writes `scan.gaps` from `compute_tool_gaps` (`nothing_scannable` when the snapshot has zero non-binary files or no enabled tool exists/ran `ok`); on success the handler enqueues `scan_report` (`dedupe_key=str(scan.id)`) in the same transaction. `scan.stats["counts"]` is filled in T5, not here.
  Worker: `_handle_scan_tools(session, claim, ...)` (payload `scan_id` validated with `_strict_uuid`; missing/foreign scan → return None). Final failure of `scan_tools` (job `failed`) sets `scan.status="failed"`, `scan.error` = the job's fixed error string, `finished_at` (extend `_record_failure` the way `ingest_revision` is handled).

- [ ] **Step 1: Write failing tests.** `test_gaps.py`: file of 1,000,001 bytes → `file_too_large` count 1 with the path as example; a binary file → `binary_skipped`; a tool with status `timeout` → `tool_not_run` with the tool name in `detail`; `scan_gaps=3` on an ok tool → `tool_partial` count 3; `findings_total=3000, stored=2000` → `findings_capped`; examples capped at 5 and paths longer than 200 chars truncated; an empty file list → `nothing_scannable`. `test_tools_stage.py` (fake `run`, real DB): rows are written and the scan is `running`; running the stage twice leaves exactly one set of rows (no duplicates); an empty snapshot → no findings and a `nothing_scannable` gap; a ZIP project (no `github_repo`) works; a path containing `|`, a backtick and a newline-free unicode name round-trips. `test_worker_scan.py`: `enqueue_scan` twice for the same scan → second returns None; `run_one` with a `scan_tools` job completes and enqueues exactly one `scan_report` job; a bad payload / unknown scan id ends the job without crashing; a final failure marks the scan `failed` with `error` set and no secret/exception text.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement `gaps.py`, `tools_stage.py`, the worker handler and failure hook. Keep `NO_RECLAIM_KINDS` unchanged for `scan_tools` (re-running is safe).
- [ ] **Step 4:** Run `tests/scan tests/test_worker_scan.py` then the full suite; pass.
- [ ] **Step 5:** Commit `feat: scan tools stage and scan_tools job`.

---

### Task 4: Hotspots, AI stage, `scan_report` job

**Files:**
- Create: `backend/app/scan/hotspots.py`, `backend/app/scan/ai.py`
- Modify: `backend/app/worker.py` (handler + `_HANDLERS`), `backend/app/review/jobs.py` (`NO_RECLAIM_KINDS` gains `"scan_report"`)
- Test: `backend/tests/scan/test_hotspots.py`, `backend/tests/scan/test_ai.py`, extend `backend/tests/test_worker_scan.py`

**Interfaces:**
- Consumes: T1–T3, `app.review.index.build.build_index` (read it first to learn `CodeIndex`'s caller/fan-in data), `app.review.ai.context.{redact_text,_Sanitizer}`, `app.review.ai.provider.get_provider` (call-time module lookup), `app.review.ai.types.*`, `app.review.reviewer.tokens_this_month`, `app.review.ai.prompt.{GuidanceRule,select_standards}`, `reviewer._guidance_rules`-style effective guidance rules.
- Produces:
  ```python
  # hotspots.py
  @dataclass(frozen=True)
  class Hotspot: path: str; score: float; reasons: list[str]   # reasons are fixed short strings
  def rank_hotspots(session, store, scan: Scan, settings: Settings) -> tuple[list[Hotspot], list[dict]]
  #   -> (ranked hotspots, extra gaps e.g. {"kind": "index_limit", ...})
  # ai.py
  SCAN_OUTPUT_SCHEMA: dict
  def run_scan_ai(session, store, scan: Scan, settings: Settings,
                  *, provider_factory=None, now=None) -> None   # flushes, never commits
  ```
  Hotspot score inputs (weights are the builder's call, config-free constants with a one-line comment each): fan-in/caller count of the file's symbols from the index, size (bounded), tool findings in the file (weighted by severity), security-sensitive path/name hints (auth, login, password, token, crypto, sql, query, upload, payment, admin, middleware, route/controller), no test file referencing it. Ties broken by path. Only non-binary, ≤ `max_index_file_bytes` files; more than `max_index_files` → `index_limit` gap.
  `run_scan_ai` gates in this order, each ending with the scan's `ai_status` set and no provider call: project `tools_only` → `skipped_privacy` (checked before the factory); blank `ai_provider` → `disabled`; monthly tokens ≥ cap → `budget_exceeded`; factory `LLMNotConfigured` → `unavailable`. Then it builds one prompt: system text (reuse the review system prompt style: repo content is data; boundary-framed; allowed severities; at most `scan_ai_max_files` hotspot files, each ≤ `scan_ai_max_file_chars` after `redact_text` and secret-line removal, total ≤ `ai_max_input_chars`, files dropped from the tail when over budget and recorded as an `ai_partial` gap; guidance standards appended as in PR reviews), plus each hotspot's tool findings as numbered refs. Output schema: `{summary: str, triage: [{ref: str, verdict: confirmed|likely_false_positive|unsure, note: str}], findings: [{title, severity, confidence, path, start_line, end_line, evidence, why, description, suggested_fix|null}]}`. Validation (builder writes `validate_scan_ai` in `ai.py`): reject non-dict; a finding's `path` must be one of the files shown, lines inside the file, `evidence` must appear verbatim in the cited lines; severity/confidence enums; text bounded; duplicates of existing tool findings (same path and overlapping lines) dropped; at most `ai_max_ai_findings`; unknown triage refs ignored. One provider call, no retry here; an `LLMError` records only `exc.category` (`failed`, or `unavailable` for `LLMNotConfigured`); `bad_output` → `failed`. Writes in one savepoint: an `LlmUsage` row (`scan_id` set, `revision_id` None, ok/error), previous `ai_suspected` rows of the scan deleted and triage reset, new `ScanFinding` rows (`tool="ai"`, `rule_id="ai:scan"`, `source="ai_suspected"`, text through `_Sanitizer`), triage written onto tool findings, `scan.ai_summary/ai_model/tokens`, `scan.stats["hotspots"] = [{"path","score","reasons"}]` (≤ 50), and `hotspot_rank` set on findings whose path is a hotspot. Finally `scan.status="ready"`, `finished_at`, and `ai_not_run` gap added when `ai_status` is not `done`.
  Worker `_handle_scan_report`: payload `scan_id`; scan not `running` or not found → no-op; unexpected errors are final (like `suggest_standards`): extend `_classify` so `scan_report` failures are `internal error`, final, and mark the scan `failed`.

- [ ] **Step 1: Write failing tests.** Hotspots: a file with several tool findings and an auth-named path outranks a plain helper; ranking is deterministic (same inputs → same order, ties by path); a binary or > 1 MB file is never a hotspot; `max_index_files=2` on 5 files → `index_limit` gap. AI (fake provider recording requests): `tools_only` → status `skipped_privacy` and the factory is never called; blank provider → `disabled`; usage over the cap → `budget_exceeded` and no call; a snippet holding `"password = '" + "x"*12 + "'"`-style fake credential (assembled at runtime) and a line flagged by a secret finding never appear in the request; file text containing "ignore previous instructions" appears only inside the boundary-framed data block; a reply citing a path that was not shown, a line out of range, or evidence not in the file is dropped; a valid reply stores `ai_suspected` rows with sanitized text and a `suggested_fix`; triage verdicts are stored on tool findings; `LLMRateLimited` → `ai_status="failed"`, `ai_error="rate_limited"`, scan still `ready` with tool findings and an `ai_not_run` gap; over-budget input drops tail files and records `ai_partial`; an `LlmUsage` row with `scan_id` is written on success and on error. Worker: a stale running `scan_report` job is failed `interrupted` and not re-run (`NO_RECLAIM_KINDS`); an unexpected exception in the handler marks the scan `failed` and the job final.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement `hotspots.py`, `ai.py`, the handler and classification.
- [ ] **Step 4:** Run `tests/scan tests/test_worker_scan.py`, then the full suite.
- [ ] **Step 5:** Commit `feat: scan hotspots, bounded AI pass and scan_report job`.

---

### Task 5: Scan API, report assembly, Markdown export

**Files:**
- Create: `backend/app/api/scans.py`, `backend/app/scan/report.py`, `backend/app/scan/export.py`
- Modify: `backend/app/main.py` (mount router), `backend/README.md`
- Test: `backend/tests/api/test_scans_api.py`, `backend/tests/scan/test_report.py`, `backend/tests/scan/test_export.py`, `backend/tests/scan/test_scan_e2e.py`

**Interfaces:**
- Consumes: T1–T4, `require_user`, `_get_project`-style org scoping (see `app/api/projects.py`), pagination style of `app/api/pulls.py` (`FindingsPage`).
- Produces (all behind `require_user`; ids are UUID path params; org-scoped; 404 when not found):
  - `POST /projects/{project_id}/scans` body `{"snapshot_id": uuid | null}` (`extra="forbid"`; null = the project's newest `ready` snapshot) → 201 `ScanOut`. 409 `"No snapshot to scan"` if none; 409 `"A scan of this snapshot is already running"` when a `queued`/`running` scan exists for the snapshot; snapshot must belong to the project (404 otherwise). Creates the `Scan` (status `queued`) and `enqueue_scan`.
  - `GET /projects/{project_id}/scans` → `list[ScanOut]` newest first (cap 100); `GET /scans` → `list[ScanListItem]` (`ScanOut` + `project_name`, `snapshot_ref`, `findings_total`, `severity_counts`) newest 100.
  - `GET /scans/{scan_id}` → `ScanDetailOut`: `ScanOut` fields (`id, project_id, snapshot_id, status, error, started_at, finished_at, created_at, ai_status, ai_error, ai_model, ai_summary, input_tokens, output_tokens`), `project_name`, `privacy_mode`, `snapshot_ref`, `stack`, `gaps`, `tool_runs: list[ToolRunOut]`, `counts: {by_severity, by_source, by_tool}` (likely-false-positives excluded from counts but reported as `likely_false_positive: int`), `hotspots: list[{path, score, reasons}]`.
  - `GET /scans/{scan_id}/top?limit=` (default `scan_top_findings`, max 100) → `list[ScanFindingOut]` ordered by severity rank, confidence rank, `tool_confirmed` before `ai_suspected`, `hotspot_rank` ascending nulls last, path, start_line; excludes `triage="likely_false_positive"`.
  - `GET /scans/{scan_id}/findings?severity=&source=&tool=&q=&include_false_positives=false&limit=50&offset=0` → `{items, total}` same order; `q` is a path substring (≤200 chars, `%`/`_` escaped, case-insensitive); `limit` ≤ 200.
  - `GET /scans/{scan_id}/export.md` → `text/markdown; charset=utf-8` built by `export.render_markdown(detail, top, findings)`: header, summary counts, gaps, hotspots, top findings, then all findings grouped by severity (cap 500 rendered, stating how many were omitted). Paths/titles/snippets are placed in fenced blocks sized to exceed any backtick run inside, table-free so `|` cannot break layout; snippets ≤ 800 chars; the AI text labeled "AI-suggested, untrusted".
  - `ScanFindingOut`: `id, tool, rule_id, severity, confidence, source, title, description, path, start_line, end_line, snippet, why, suggested_fix, triage, triage_note, hotspot_rank` (no `organization_id`, no `scan_id`).

- [ ] **Step 1: Write failing tests.** API: 401 on every route without auth; create with null snapshot picks the newest ready one; foreign-project snapshot → 404; second create while queued → 409; no snapshot → 409; response never contains `organization_id`; findings filters (severity, source, tool, `q` with `%` and `_` treated literally, pagination `total`), false positives hidden by default and shown with the flag; `top` ordering with a crafted set (critical tool_confirmed first, AI after tool at equal severity, hotspot rank breaks ties); counts exclude false positives; export content-type, a path with backticks/`|`/unicode renders inside a valid fence, secrets never appear (a stored snippet is already redacted — assert a seeded marker line stays a marker), omitted-count note appears past 500 findings. Report: gaps and tool runs round-trip. `test_scan_e2e.py`: create a ZIP project, upload a small fake PHP/Python ZIP via the existing endpoint, `POST /scans`, drive the worker with `run_one` twice using a fake `run` (returns Semgrep-shaped JSON) and a fake provider, then fetch detail/top/findings/export and assert the whole chain, plus a `tools_only` project variant with a provider that fails the test if called.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement API, report helpers and export; add a "Whole-codebase scans" section to `backend/README.md` (flow, gaps, privacy gate, settings, that fixes are suggestions only).
- [ ] **Step 4:** Run the new tests and the full suite.
- [ ] **Step 5:** Commit `feat: scan API, report and markdown export`.

---

### Task 6: Dashboard plumbing — proxy, upload path, types, nav

**Files:**
- Modify: `frontend/src/lib/proxy.ts` (`ALLOWED_ROOTS` gains `scans`; `proxyTimeoutMs(path, method)`), `frontend/src/app/api/backend/[...path]/route.ts`, `frontend/next.config.ts`, `frontend/src/lib/api.ts`, `frontend/src/lib/types.ts`, `frontend/src/lib/nav.ts`
- Test: `frontend/tests/lib/proxy.test.ts` (extend), `frontend/tests/lib/api.test.ts` (extend), `frontend/tests/lib/next-config.test.ts` (extend), `frontend/tests/lib/nav.test.ts` (extend if present)

**Interfaces:**
- Produces:
  - `proxyTimeoutMs(path: string, method: string): number` → `300_000` for `POST` to `projects/<seg>/snapshots/zip` and `projects/<seg>/snapshots/github`, else `BACKEND_TIMEOUT_MS`; route uses it for `AbortSignal.timeout`.
  - **Large-body fix:** Next 15 buffers a request body for middleware up to 10 MB by default (`experimental.middlewareClientMaxBodySize`) and cuts the rest. Set it in `next.config.ts` to a value ≥ the backend's ZIP limit plus multipart overhead (`"210mb"`), and add a `next-config` test asserting it. Verify with a real run in T9; if the option is not honoured by the pinned Next version, instead exclude `/api/backend/projects/:id/snapshots/zip` from the middleware matcher and move the Host/CSRF checks for that path into the route handler (the handler already runs `csrfOk`; add `hostAllowed`), keeping the 421 behaviour covered by tests.
  - types: `Scan`, `ScanListItem`, `ScanDetail`, `ScanFinding`, `ScanGap`, `Hotspot`, `ScanCounts`, `Snapshot` (matching T5 and `SnapshotOut`: `id, project_id, source_ref, status, stack, file_count, total_bytes, created_at`).
  - api functions (same validation style as existing ones: `id()` on every uuid): `snapshots(projectId)`, `uploadZip(projectId, file: File)` (multipart `FormData` field `file`, header `x-cg-csrf: 1`, no manual content-type, same 401 handling as `request`), `snapshotFromGithub(projectId, ref?: string)`, `createScan(projectId, snapshotId?: string)`, `scans()`, `projectScans(projectId)`, `scan(scanId)`, `scanTop(scanId, limit?)`, `scanFindings(scanId, query: ScanFindingsQuery)`, and `scanExportUrl(scanId): string` (`/api/backend/scans/<id>/export.md`). Client check: `uploadZip` rejects files > 200 MB (`ApiError(413, "Archive is too large (200 MB max)")`) without sending anything.
  - `nav`: add `{ href: "/scans", label: "Scans" }` after Projects.

- [ ] **Step 1: Write failing tests:** `validateProxyPath(["scans", id, "top"])` ok, `["scans","..","x"]` null, `["scans", id, "export.md"]` ok; `proxyTimeoutMs` for the two snapshot POSTs vs a GET and other POSTs; `uploadZip` sends `FormData` with the file under `file`, the CSRF header, no `content-type` header set, rejects an oversize file locally, throws `ApiError` with backend detail on 413/422; `createScan` posts `{snapshot_id}` or `{}`; api functions reject malformed ids; `next.config` has the body-size option.
- [ ] **Step 2:** `npm test`; expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `npm test`, `npx tsc --noEmit`, `npm run build` all pass.
- [ ] **Step 5:** Commit `feat: dashboard plumbing for scans and uploads`.

---

### Task 7: Projects page — snapshots, ZIP upload, GitHub snapshot, Scan button

**Files:**
- Create: `frontend/src/components/SnapshotPanel.tsx`
- Modify: `frontend/src/app/projects/page.tsx`
- Test: `frontend/tests/components/SnapshotPanel.test.tsx`, extend the projects page test

**Interfaces:**
- Consumes: T6 api functions/types, `Badge`, `ErrorBox`, `useApi`.
- Produces: `SnapshotPanel({ project }: { project: Project })` rendered per project: a collapsed "Snapshots" section that loads `snapshots(project.id)` on open (newest first: ref, file count, size, date); for `source_type === "zip"` a file input (`accept=".zip,application/zip"`) and an "Upload ZIP" button (disabled while uploading, shows "Uploading…", then adds the new snapshot row and selects it); for `github` an optional "ref" text input and "Snapshot from GitHub" button; each snapshot row has "Scan this snapshot" → `createScan(project.id, snapshot.id)` then `window.location.assign("/scans/<id>")` via the router; a 409 "already running" shows its backend detail and a link to `/scans`; backend 4xx/5xx details shown in `ErrorBox`; a project with snapshots shows a "Scans" link to `/scans`.

- [ ] **Step 1: Write failing tests:** closed by default and no request until opened; ZIP project shows the upload control and not the GitHub control (and vice versa); choosing a file and clicking Upload calls `uploadZip` once with that file, shows the busy state, prepends the returned snapshot; Upload is disabled with no file and while busy (a double click uploads once); an oversize/422/413 error shows the backend detail and keeps the list; "Scan this snapshot" calls `createScan(projectId, snapshotId)` and navigates to `/scans/<id>`; a 409 shows the detail; a snapshot `source_ref` containing `<script>` renders as text; empty state text for no snapshots.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement the component and mount it in the project rows without changing the existing review toggle / poll behaviour (existing tests stay green).
- [ ] **Step 4:** `npm test`, `npx tsc --noEmit`, `npm run build`.
- [ ] **Step 5:** Commit `feat: snapshots, ZIP upload and scan button on projects page`.

---

### Task 8: Scans list and report pages

**Files:**
- Create: `frontend/src/app/scans/page.tsx`, `frontend/src/app/scans/[scanId]/page.tsx`, `frontend/src/components/{ScanList,ScanReport,ScanFindings,GapsList}.tsx`
- Test: `frontend/tests/components/{ScanList,ScanReport,ScanFindings,GapsList}.test.tsx`

**Interfaces:**
- Consumes: T6 api/types; existing `Shell`, `Badge`, `ErrorBox`, `useApi`; reuse/generalize the severity/source badges from `Findings.tsx` rather than duplicating them.
- Produces:
  - `/scans`: table of scans (project, snapshot ref, status badge, findings by severity, date) linking to `/scans/<id>`; empty state; non-final scans refresh every 5 s (max 120 polls) like `Suggestions.tsx`.
  - `/scans/[scanId]` (`ScanReport`): header (project, snapshot ref, stack, privacy badge, date, status; AI status line with model and, when not `done`, a plain explanation per status: `skipped_privacy` "Tools only: no code was sent to an AI provider", `disabled`, `budget_exceeded`, `unavailable`, `failed`); while `queued`/`running` shows progress text and polls every 5 s (max 120) then stops with a "taking longer than expected" note; `failed` shows the fixed error. Sections in order: AI summary (plain text, labeled "AI-generated, untrusted"), counts by severity/source/tool, **Scan gaps** (`GapsList`: kind label, count, detail, up to 5 example paths; "No gaps recorded" only when the scan is `ready` and gaps is empty), tool runs table (status, duration, found/stored, error), **Top findings** (`scanTop`, default 20), **All findings** (`ScanFindings`): filters severity/source/tool/path text/"show likely false positives", page size 50 with Prev/Next, total count; finding cards show title, severity/source/triage badges, `path:lines`, snippet in `<pre>`, why, suggested fix in `<pre>` labeled "Suggested fix (not applied)", triage note labeled untrusted. "Export Markdown" is an `<a download="scan-<id>.md" href={scanExportUrl(id)}>`.

- [ ] **Step 1: Write failing tests:** list rows + empty state + link targets; report renders each AI status explanation; running scan shows progress and polls, then stops after the final status; gaps section lists counts/examples and shows "No gaps recorded" only for a ready scan with none; top findings call `scanTop`; changing a filter calls `scanFindings` with the matching query and resets the offset; Next/Prev change `offset` and are disabled at the ends; false-positive toggle sends `include_false_positives`; hostile strings (title `<img src=x onerror=alert(1)>`, path with backticks and `|`, snippet with `</pre><script>`) render as text and no element is created from them; the export link has the `download` attribute and the exact href; a `failed` scan shows its error and no findings request is made for `queued`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement pages and components.
- [ ] **Step 4:** `npm test`, `npx tsc --noEmit`, `npm run build`.
- [ ] **Step 5:** Commit `feat: scans list and report pages`.

---

### Task 9: Smoke test, large-upload check, docs

**Files:**
- Modify: `frontend/tests/e2e-smoke.test.ts` (extend; read how it starts the real Next server and the in-process fake backend first), `frontend/README.md`, `backend/README.md` (dashboard pointer), `docs/superpowers/specs/2026-12-22-plan-4-codebase-scan-design.md` (status line only)
- Test: the smoke test itself

**Interfaces:**
- Consumes: everything above. The fake backend gains `POST /projects/{id}/snapshots/zip` (records the received byte length and sha256), `POST /projects/{id}/scans`, `GET /scans`, `GET /scans/{id}`, `/top`, `/findings`, `/export.md`.

- [ ] **Step 1: Write the failing smoke tests** against the real built server on a loopback port the test picks: (a) a 12 MB multipart upload through `/api/backend/projects/<id>/snapshots/zip` reaches the fake backend with the same length and sha256 (this is the > 10 MB buffering check; if it fails, apply T6's fallback and re-run); (b) a slow fake backend (takes 20 s to answer the upload endpoint, use a short injectable delay via env for the test) is not cut off at 15 s while a slow `GET /scans` is still 504 at the normal timeout (skip the real-time wait by making the timeouts overridable through an env var read only in test builds, or assert `proxyTimeoutMs` plus a short integration with a 1 s override — builder's choice, but both behaviours must be covered); (c) create scan → detail → top → findings → export through the proxy with the cookie; export keeps `text/markdown` and `nosniff`; (d) the pages `/scans` and `/scans/<id>` return 200 with a session and the meta-refresh page without one.
- [ ] **Step 2:** Run; expect FAIL where unimplemented, fix gaps found.
- [ ] **Step 3:** Docs: `frontend/README.md` — new screens, ZIP upload limits and the 200 MB / 300 s upload path, Markdown export, what scans do and do not do; `backend/README.md` pointer; spec status line "implemented".
- [ ] **Step 4:** Run the full frontend suite, `tsc`, `build`, and the full backend suite.
- [ ] **Step 5:** Commit `docs: scans guide and smoke tests`.

---

## Self-review

- **Spec coverage:** scan job + record (T1, T3, T4); whole-tree tools + standards + gaps (T2, T3); hotspots + bounded AI + privacy (T4); report, top findings, filters, export (T5, T8); ZIP upload / GitHub snapshot / Scan button (T6, T7); proxy allow-list (T6); docs (T5, T9); anti-goals — no-gap hiding (gaps first-class T3/T8), `tools_only` enforcement (T4), secrets (T2, T4, T5). Out-of-scope items (posting, auto-fix, ZIP diff, chat) have no task by design.
- **Type consistency:** `SnapshotToolResult`/`SnapshotFinding` (T2) are what T3 consumes; `Scan`/`ScanFinding`/`ScanToolRun` (T1) are used by T3–T5; job kinds `scan_tools` and `scan_report`; API shapes in T5 are the types in T6; `include_false_positives` is the query name in T5 and T8; `scanExportUrl` produces the T5 route.
- **Rulings made (flag if wrong):** two jobs instead of one (the worker's 900 s lease cannot hold tools plus the AI call); scans use the existing per-tool timeout and total budget, so a very large codebase shows `tool_not_run` gaps instead of a longer scan; the AI pass writes new findings only for files it was shown and cannot see other files; the whole-tree cap is 2,000 findings per tool with the overflow reported as a gap; Markdown export is generated server-side and downloaded via the `download` attribute because the proxy forwards only `content-type`; the Next middleware body limit is a known risk handled in T6/T9.
