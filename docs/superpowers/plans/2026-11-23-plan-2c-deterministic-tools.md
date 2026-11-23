# Plan 2C — Deterministic Tools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every ready PR revision, run Semgrep (our own offline rule pack), Gitleaks and Ruff in locked-down Docker containers against the head snapshot, normalise their output to the spec's finding model, mark which findings sit on lines the PR changed, and expose them through the API.

**Architecture:** A new `run_tools` job (enqueued next to `analyze_revision` when ingest succeeds) calls `run_tools(session, store, revision, settings)`. Each tool is an adapter (image, argv, output parser) executed by one sandbox runner (`docker run` with no network, read-only root, dropped capabilities, resource limits, hard timeout, capped output). Findings are mapped back onto real snapshot files, flagged `in_diff` from the revision's changed ranges, and stored in `findings` plus one `tool_runs` row per tool. Tool facts only; nothing here calls an AI or GitHub.

**Tech Stack:** Python 3.13 venv, `subprocess` + Docker CLI (Docker Desktop is already used for Postgres), SQLAlchemy/Alembic, pinned images `semgrep/semgrep:1.99.0`, `zricethezav/gitleaks:v8.21.2`, `ghcr.io/astral-sh/ruff:0.8.4` (manifests verified to exist).

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§8 Deterministic tools + finding model, §8b standards "tool-confirmed", §4 anti-goals, §7 "PR review flags only changed lines; legacy debt only in codebase scans"). Overview: `docs/superpowers/plans/2026-11-23-plan-2-overview.md`. Builds on Plans 2A (jobs, worker, revisions) and 2B (analysis job pattern).

## Global Constraints

- Run tests from `D:/codeguard/backend` with `.venv/Scripts/python -W error -m pytest -q tests` (plain `pytest .` breaks on leftover `backend/snapshots/*/tests`). Baseline: 1073 passed. DB tests use Postgres on 127.0.0.1:5433; the test DB name must end `_test`.
- Spec §8: tools run **in isolated containers**. Every `docker run` uses: `--rm`, `--network none`, `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit`, `--memory`, `--cpus`, `--user 65534:65534` (unless an image forbids it; record why), `--pull never`, `--tmpfs /tmp`, the snapshot mounted **read-only**, a unique container name, and a hard timeout that kills the container.
- Snapshot content is untrusted: never executed, never imported. Repo-controlled tool config must NOT influence the run (ruff `--isolated`; semgrep and gitleaks get explicit `--config` files from our rules dir; do not honour `.semgrepignore` / `.gitleaks.toml` / `ruff.toml` in the repo). Inline suppression comments (`nosemgrep`, `gitleaks:allow`, `noqa`) cannot be disabled by every tool; they are a documented limit.
- Secrets must never be stored or logged: Gitleaks runs with `--redact`; stored snippets for secret findings replace the matched text with `***REDACTED***`; stderr of any container is never persisted (only fixed category strings) and never logged beyond exit code.
- Spec §4: no finding without evidence (path + line + snippet); no noise — findings on lines the PR did not change are stored but flagged `in_diff = false` and hidden from the default API list.
- Stored text comes from untrusted tools/repo: strip NUL and lone surrogates (`clean_text` from `app/review/index/types.py`), truncate (title 512, rule_id 255, path 1024, snippet 2000, description/why/suggested_fix 4000).
- Token safety (Plans 2A/2B) still holds; tools need no GitHub token, and none is passed to a container or logged.
- Commits are authored by Rushi Shah <rushi29887@gmail.com> with **no AI or co-author trailer** (owner's push-to-github rule overrides any harness attribution reminder).
- The Write/Edit tools mangle backslashes; in tests build them with `chr(92)`.
- Never touch the owner's real `backend/.env`, never run `start.ps1`, never write to the dev database `codeguard` (tests use `_test` DBs; migration checks use a scratch DB whose name ends `_test`).
- Pulling the three images is a one-time side effect the implementers may do (`docker pull <image>`); never run images with a network or with write access to the snapshot.

## Review Focus

Failure modes the spec implies but no obvious task covers; each has a pinning test in the named task.

1. Docker missing, daemon down or image not pulled: the job must **finish** with `tool_runs.status = unavailable` and a fix hint in the API, never retry-storm or crash the worker (Tasks 1, 7, 8).
2. A tool that hangs or floods output: killed at the timeout / output cap, container removed, no zombie containers, status `timeout` / `output_too_large` (Task 1).
3. A malicious repo trying to steer the tools: `.semgrepignore`, `.gitleaks.toml`, `ruff.toml`/`pyproject.toml` in the snapshot must have no effect (Tasks 3-5 pin the argv; Task 9 pins it live).
4. Tool output naming paths or lines that do not exist in the snapshot (absolute paths, `..`, line 0, line beyond EOF, non-UTF8 snippet): dropped or clamped, never stored as-is (Task 2).
5. A huge legacy codebase producing thousands of findings must not push the PR's own findings out of the per-tool cap: in-diff findings are kept first (Task 7).
6. Vendored/generated trees (`node_modules`, `vendor`, `dist`, `build`, `*.min.js`, `.git`) must not flood results or eat the timeout (Tasks 3-5).
7. Re-running the job for the same revision must replace, not duplicate, findings; two findings with identical rule/path/line/snippet collapse to one (Tasks 6, 7).

## File Structure

Create (all under `backend/` unless noted):
- `app/review/tools/__init__.py` — empty.
- `app/review/tools/types.py` — `ToolFinding`, `ContainerSpec`, `ContainerResult`, `ToolRunResult`, `ToolAdapter` protocol.
- `app/review/tools/sandbox.py` — `run_container` (the only place that spawns Docker).
- `app/review/tools/normalize.py` — path/line/text normalisation helpers shared by adapters.
- `app/review/tools/gitleaks.py`, `semgrep.py`, `ruff.py` — one adapter each.
- `rules/semgrep/*.yml`, `rules/gitleaks.toml` — our own offline rule pack.
- `app/review/tools/runner.py` — `run_tools` orchestration and persistence.
- `migrations/versions/0005_tool_findings.py`.
- Tests: `tests/review/tools/__init__.py`, `test_sandbox.py`, `test_normalize.py`, `test_gitleaks.py`, `test_semgrep.py`, `test_ruff.py`, `test_rules.py`, `test_runner.py`, `test_e2e_tools.py`, `test_live_tools.py` (opt-in), recorded samples in `tests/review/tools/samples/`, `tests/test_models_tools.py`, `tests/api/test_findings_api.py`.

Modify: `app/config.py`, `app/models.py`, `app/ingestion/store.py` (add `LocalSnapshotStore.path_for`), `app/worker.py`, `app/api/pulls.py`, `pyproject.toml` (dev dep `pyyaml` for rule-file tests), `backend/README.md`.

---

### Task 1: Settings, shared types, sandbox runner

**Files:**
- Modify: `app/config.py`, `app/ingestion/store.py`, `pyproject.toml`
- Create: `app/review/tools/__init__.py`, `app/review/tools/types.py`, `app/review/tools/sandbox.py`
- Test: `tests/review/tools/__init__.py`, `tests/review/tools/test_sandbox.py`, `tests/test_store_path_for.py` (or extend the existing store tests)

**Interfaces:**
- Produces (`config.py` Settings fields): `docker_bin: str = "docker"`, `tools_enabled: list[str] = ["semgrep", "gitleaks", "ruff"]`, `semgrep_image: str = "semgrep/semgrep:1.99.0"`, `gitleaks_image: str = "zricethezav/gitleaks:v8.21.2"`, `ruff_image: str = "ghcr.io/astral-sh/ruff:0.8.4"`, `tool_timeout_seconds: int = 180`, `tools_total_budget_seconds: int = 600`, `tool_memory: str = "1g"`, `tool_cpus: str = "1.0"`, `tool_pids_limit: int = 256`, `tool_max_output_bytes: int = 20 * 1024 * 1024`, `max_findings_per_tool: int = 500`, `ruff_select: str = "E9,F63,F7,F82"`, `extra_semgrep_rules_dir: str | None = None`, `rules_dir: str = "rules"` (relative to `backend/`).
- Produces (`store.py`): `LocalSnapshotStore.path_for(snapshot_id: UUID) -> Path` — the resolved snapshot directory (same path logic as the private `_snapshot_dir`; raises `FileNotFoundError` when it does not exist). Not added to the `SnapshotStore` Protocol.
- Produces (`types.py`):
  - `ToolFinding(tool: str, rule_id: str, severity: str, title: str, description: str, path: str, start_line: int, end_line: int, snippet: str, why: str, suggested_fix: str | None, confidence: str)` — frozen dataclass; `severity` in `critical|high|medium|low|info`; `confidence` in `high|medium|low`; `path` is snapshot-relative POSIX.
  - `ContainerSpec(image: str, args: list[str], src_dir: Path, rules_dir: Path | None)` — `src_dir` is mounted at `/src` read-only, `rules_dir` (when set) at `/rules` read-only; `args` is everything after the image name.
  - `ContainerResult(status: str, exit_code: int | None, stdout: bytes, duration_ms: int)` — `status` in `ok|timeout|output_too_large|unavailable|failed`.
  - `ToolRunResult(tool: str, status: str, findings: list[ToolFinding], duration_ms: int, version: str | None, error: str | None, findings_total: int)` — `status` in `ok|unavailable|timeout|failed|output_too_large`.
  - `ToolAdapter` Protocol: `name: str`, `image(settings) -> str`, `spec_args(settings) -> list[str]`, `uses_rules: bool`, `ok_exit_codes: frozenset[int]`, `parse(stdout: bytes) -> list[ToolFinding]` (paths already relative to the snapshot root; raises `ValueError` on unparseable output).
- Produces (`sandbox.py`): `run_container(spec: ContainerSpec, settings: Settings, *, popen=subprocess.Popen) -> ContainerResult`. `popen` is injectable for tests.

Behaviour of `run_container`: builds `[docker_bin, "run", "--rm", "--name", f"cg-{uuid4().hex[:12]}", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(...), "--memory", ..., "--cpus", ..., "--user", "65534:65534", "--pull", "never", "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m", "--mount", f"type=bind,source={src},target=/src,readonly", (rules mount likewise at /rules), image, *args]`; uses `--mount` (not `-v`) so Windows drive-letter paths work. Streams stdout through a reader thread that stops and kills the container once `tool_max_output_bytes` is exceeded (`output_too_large`). A timer enforces `tool_timeout_seconds`: on expiry run `docker kill <name>` (ignore errors), mark `timeout`. `FileNotFoundError` for the docker binary → `unavailable`. Docker exit code 125 or 126/127 from the daemon (image missing with `--pull never`, daemon unreachable) → `unavailable`; stderr is read only to classify these and discarded. Any other `OSError` → `failed`. The tool's own exit code is returned in `exit_code`; deciding whether it is acceptable is the caller's job (`ok_exit_codes`). Stdout bytes are returned raw. stderr is never returned or logged (log the exit code only).

- [ ] **Step 1: Write failing tests** with a fake `popen` (a small class exposing `stdout` stream, `wait`, `poll`, `kill`, `returncode`, `stderr`): the exact argv list contains every hardening flag above, the image, then the tool args, and the `--mount` strings for src and rules (rules absent when `rules_dir=None`); success returns stdout bytes and `exit_code` 1 untouched as `status="ok"`; docker binary missing (`FileNotFoundError`) → `unavailable`; fake exit 125 with stderr "Unable to find image" → `unavailable`; a fake that never exits → `timeout` with `docker kill cg-...` invoked (use `tool_timeout_seconds=1`); output over the cap → `output_too_large` and kill invoked; stderr text never appears in the result or in captured logs; `store.path_for` returns the snapshot dir for a stored snapshot and raises `FileNotFoundError` for an unknown id.
- [ ] **Step 2: Run** `.venv/Scripts/python -W error -m pytest -q tests/review/tools tests/test_store_path_for.py`, expect FAIL (modules missing).
- [ ] **Step 3: Implement** settings, `path_for`, types and `run_container`. Add `pyyaml` to the `dev` extra in `pyproject.toml` and install (`.venv/Scripts/python -m pip install -e ".[dev]"`).
- [ ] **Step 4: Run** the new tests then the full suite, expect PASS (1073 + new).
- [ ] **Step 5: Commit** `feat: docker sandbox runner for analysis tools`.

---

### Task 2: Normalisation helpers

**Files:**
- Create: `app/review/tools/normalize.py`
- Test: `tests/review/tools/test_normalize.py`

**Interfaces:**
- Consumes: `clean_text(value: str, limit: int) -> str` from `app/review/index/types.py`.
- Produces:
  - `rel_path(raw: str) -> str | None` — maps a tool-reported path to a snapshot-relative POSIX path: strips a leading `/src/` or `./`, converts backslashes, rejects (returns None) absolute paths that are not under `/src`, any `..` segment, NUL, empty, or length > 1024.
  - `clamp_lines(start: int, end: int, line_count: int) -> tuple[int, int] | None` — None when `start < 1` after int coercion or `start > line_count` (or `line_count == 0`); otherwise `(start, min(max(end, start), line_count))`.
  - `bounded(value: object, limit: int) -> str` — `clean_text(str(value), limit)` tolerant of non-strings/None.
  - `redact(text: str, secrets: Iterable[str]) -> str` — replaces every non-empty secret substring with `***REDACTED***`.
  - `line_slice(data: bytes, start: int, end: int, max_chars: int = 2000) -> str` — decodes (`errors="replace"`) lines `start..end` (1-based, inclusive) of `data` for snippets, cleaned and truncated; used so snippets come from the snapshot, not from tool output.
  - `SEVERITIES = ("critical","high","medium","low","info")` and `norm_severity(value: str, default: str) -> str`.

- [ ] **Step 1: Write failing tests**: `rel_path("/src/app/a.py") == "app/a.py"`, `"./a.py" → "a.py"`, `"app" + chr(92) + "a.py" → "app/a.py"`, `"/etc/passwd"`, `"/src/../etc"`, `"a/../b"`, `""`, NUL, 2000-char path → None; `clamp_lines(0, 3, 10) is None`, `(11, 12, 10) is None`, `(3, 99, 10) == (3, 10)`, `(5, 2, 10) == (5, 5)`, `(1, 1, 0) is None`; `bounded(None, 5) == ""`; `redact("key=abcd", ["abcd"]) == "key=***REDACTED***"` and empty secret ignored; `line_slice` on CRLF input, invalid UTF-8 bytes, lone-surrogate-free output; `norm_severity("WARNING", "low") == "low"` for unknown, known passthrough lower-cased.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: tool output normalisation helpers`.

---

### Task 3: Gitleaks adapter

**Files:**
- Create: `app/review/tools/gitleaks.py`, `rules/gitleaks.toml`
- Test: `tests/review/tools/test_gitleaks.py`, sample under `tests/review/tools/samples/gitleaks.json`

**Interfaces:**
- Consumes: Task 1 types, Task 2 helpers.
- Produces: module-level `ADAPTER: ToolAdapter` (`name="gitleaks"`, `uses_rules=True`, `ok_exit_codes=frozenset({0, 1})`). `spec_args(settings)` returns the argv after the image, e.g. `["dir", "/src", "--no-banner", "--no-git", "--redact", "--exit-code", "1", "--config", "/rules/gitleaks.toml", "--report-format", "json", "--report-path", "-", "--max-target-megabytes", "1"]` — **verify each flag against the real image in Step 1 and adjust**. `parse(stdout)` returns one `ToolFinding` per leak: `rule_id = RuleID`, `title = "Possible secret: <Description>"`, `severity="high"`, `confidence="medium"`, `why = "Committed secrets can be extracted from the repository by anyone with read access and must be rotated."`, `suggested_fix = "Remove the secret from the code, rotate it, and load it from the environment or a secret manager."`, `snippet` = the finding's `Line`/`Match` text with every `Secret` value replaced via `redact` (never the raw secret), `path = rel_path(File)`, lines from `StartLine`/`EndLine`.
- `rules/gitleaks.toml`: `[extend] useDefault = true` plus an `[allowlist]` of paths: `node_modules/`, `vendor/`, `dist/`, `build/`, `.git/`, lock files (`package-lock.json`, `composer.lock`, `yarn.lock`, `poetry.lock`) and `*.min.js`. Our config is the **only** config used (`--config` explicit).

- [ ] **Step 1: Explore against the real image** (`docker pull zricethezav/gitleaks:v8.21.2`): build a scratch dir (in the scratchpad) with one file holding a fake AWS key and one clean file, run the exact `docker run` produced by `sandbox.run_container` (or an equivalent manual command with the same flags), capture stdout JSON, save as the sample (redacted by the tool — verify the secret is not present in the sample), and note the exit code. Adjust `spec_args` until the run works with `--network none --read-only --user 65534:65534`; record any flag that had to differ (e.g. `--user`) as a `Ruling:` in your report.
- [ ] **Step 2: Write failing tests**: parse the recorded sample → expected `ToolFinding` fields (rule id, path with `/src/` stripped, line numbers, severity/confidence, snippet contains `***REDACTED***` and not the secret value); a finding with path `/etc/passwd` or `../x` is dropped; empty stdout (`b""`) and `b"null"` and `b"[]"` → `[]`; invalid JSON → `ValueError`; argv contains `--config` `/rules/gitleaks.toml`, `--redact`, `--no-git`, and **no** repo path other than `/src`; the config file parses as TOML (`tomllib`), extends the default ruleset, and allowlists `node_modules/` (a path regex in the allowlist matches `node_modules/x/y.js`).
- [ ] **Step 3: Run**, expect FAIL. **Step 4: Implement.** **Step 5: Run** new tests then suite, expect PASS.
- [ ] **Step 6: Commit** `feat: gitleaks adapter`.

---

### Task 4: Semgrep adapter and rule pack

**Files:**
- Create: `app/review/tools/semgrep.py`, `rules/semgrep/python.yml`, `rules/semgrep/javascript.yml`, `rules/semgrep/php.yml`
- Test: `tests/review/tools/test_semgrep.py`, `tests/review/tools/test_rules.py`, sample under `tests/review/tools/samples/semgrep.json`

**Interfaces:**
- Produces: `ADAPTER` (`name="semgrep"`, `uses_rules=True`, `ok_exit_codes=frozenset({0, 1})`). `spec_args(settings)`: `["semgrep", "scan", "--config", "/rules", "--json", "--quiet", "--metrics", "off", "--disable-version-check", "--no-git-ignore", "--timeout", "20", "--max-target-bytes", "1000000", "--exclude", "node_modules", "--exclude", "vendor", "--exclude", "dist", "--exclude", "build", "--exclude", ".git", "--exclude", "*.min.js", "/src"]` plus whichever flag makes semgrep ignore a repo `.semgrepignore` (candidates: `--x-ignore-semgrepignore-files`; **verify against the real image**). When `settings.extra_semgrep_rules_dir` is set the runner mounts it and adds a second `--config`; keep that out of this task (YAGNI) unless trivial — otherwise record it as a deferred item.
- `parse(stdout)`: reads `results[]`: `rule_id = check_id` (last dotted segment kept in `title`), `severity` from `extra.metadata.severity` if present else mapped from `extra.severity` (`ERROR→high`, `WARNING→medium`, `INFO→low`), `confidence = extra.metadata.confidence` normalised else `"medium"`, `description = extra.message`, `why = extra.metadata.why` else a generic line, `suggested_fix = extra.fix` or `extra.metadata.fix` else None, `snippet` from `extra.lines` (cleaned; Semgrep may return `"requires login"` for lines — if so the runner re-slices from the snapshot, so the adapter returns an empty snippet and sets nothing else). Paths via `rel_path(path)`; lines from `start.line`/`end.line`. `errors[]` in the output are ignored (never stored).
- Rule pack (ours, offline, personal-use): about 8-12 high-signal rules total across the files, each with `id`, `message`, `severity`, `languages`, a `pattern`/`pattern-either`, and `metadata: {severity, confidence, why, fix, category}`. Required rule ids (exact, all prefixed `codeguard.`): `python.eval-exec` (eval/exec on non-literal), `python.subprocess-shell-true`, `python.sql-string-format` (execute with f-string/%/.format), `python.yaml-unsafe-load`, `python.pickle-loads`, `javascript.eval`, `javascript.innerhtml-assignment`, `javascript.child-process-exec-concat`, `php.eval`, `php.unserialize-user-input` (unserialize on `$_GET/$_POST/$_REQUEST/$_COOKIE`), `php.sql-concat-superglobal`, `php.shell-exec-superglobal`.

- [ ] **Step 1: Explore against the real image** (`docker pull semgrep/semgrep:1.99.0`): write the rules, a scratch tree with one vulnerable and one clean sample per rule (in the scratchpad), run the sandboxed command, capture stdout JSON as the sample (trim to a few results), and confirm `semgrep --validate --config /rules` passes inside the container. Confirm the `.semgrepignore`-ignoring flag works by adding a `.semgrepignore` that lists the vulnerable file and checking it is still scanned; record the flag you used.
- [ ] **Step 2: Write failing tests**: parse the recorded sample → expected findings (severity mapping both via metadata and via ERROR/WARNING/INFO fallback built from small hand-made JSON), `/src/` stripped, bad paths dropped, `errors[]` ignored, empty/invalid input behaviour as in Task 3; argv contains `--config /rules`, `--metrics off`, `--disable-version-check`, the semgrepignore-ignoring flag, the excludes, and `/src` last; `test_rules.py` loads every `rules/semgrep/*.yml` with `yaml.safe_load` and asserts: all required ids present exactly once, every rule has `message`, `severity` in `{ERROR, WARNING, INFO}`, `languages` non-empty, one of `pattern`/`patterns`/`pattern-either`/`pattern-regex`, and `metadata` has `severity`, `confidence`, `why`, `category`.
- [ ] **Step 3: Run**, expect FAIL. **Step 4: Implement** adapter and rule files. **Step 5: Run** new tests then suite, expect PASS.
- [ ] **Step 6: Commit** `feat: semgrep adapter and rule pack`.

---

### Task 5: Ruff adapter

**Files:**
- Create: `app/review/tools/ruff.py`
- Test: `tests/review/tools/test_ruff.py`, sample under `tests/review/tools/samples/ruff.json`

**Interfaces:**
- Produces: `ADAPTER` (`name="ruff"`, `uses_rules=False`, `ok_exit_codes=frozenset({0, 1})`). `spec_args(settings)`: `["check", "/src", "--isolated", "--output-format", "json", "--select", settings.ruff_select, "--no-cache", "--force-exclude", "--exclude", "node_modules", "--exclude", "vendor", "--exclude", "dist", "--exclude", "build"]` (no `--exit-zero`: exit code 1 means violations found and is in `ok_exit_codes`) — **verify the entrypoint and every flag against the real image** (`ghcr.io/astral-sh/ruff:0.8.4` has `ruff` as entrypoint; confirm). `--isolated` is mandatory so no `pyproject.toml`/`ruff.toml` from the repo applies.
- `parse(stdout)`: JSON array of `{code, message, filename, location{row}, end_location{row}, fix}`: `rule_id = "ruff:" + code`, `title = message`, `severity="medium"` (`E9`/`F63`/`F7` syntax-level → `high`), `confidence="high"`, `why = "Reported by Ruff as a likely runtime error or syntax problem."`, `suggested_fix = fix.message` when present else None, snippet empty (runner re-slices from the snapshot), path via `rel_path`.

- [ ] **Step 1: Explore against the real image** (`docker pull ghcr.io/astral-sh/ruff:0.8.4`): scratch file with an undefined name, a syntax error file and a clean file plus a repo-level `ruff.toml` that tries to `ignore = ["ALL"]`; run sandboxed; save the JSON as the sample; confirm `--isolated` defeats the repo config and the syntax-error file is reported.
- [ ] **Step 2: Write failing tests**: sample parse; severity high for `E9xx`/`F63x`/`F7xx`, medium for `F821`; bad paths dropped; empty (`b"[]"`, `b""`) → `[]`; invalid JSON → `ValueError`; argv contains `--isolated`, `--select` with the settings value, `--no-cache`, the excludes, and `/src`.
- [ ] **Step 3: Run**, expect FAIL. **Step 4: Implement.** **Step 5: Run** tests then suite, expect PASS.
- [ ] **Step 6: Commit** `feat: ruff adapter`.

---

### Task 6: Findings models and migration

**Files:**
- Modify: `app/models.py`
- Create: `migrations/versions/0005_tool_findings.py`
- Test: `tests/test_models_tools.py`

**Interfaces:**
- Produces models (follow `_Common` and the naming style of `RevisionAnalysis`):
  - `ToolRun`, table `tool_runs`: `revision_id` UUID FK `pull_request_revisions.id` indexed; `tool` String(32); `status` String(16) CHECK `ck_tool_runs_status in ('ok','unavailable','timeout','failed','output_too_large')`; `version` String(64) null; `duration_ms` Integer; `findings_total` Integer; `findings_stored` Integer; `error` String(255) null; UNIQUE `uq_tool_runs_revision_id_tool (revision_id, tool)`.
  - `Finding`, table `findings`: `revision_id` UUID FK indexed; `tool` String(32); `rule_id` String(255); `severity` String(16) CHECK `ck_findings_severity in ('critical','high','medium','low','info')`; `confidence` String(16) CHECK `ck_findings_confidence in ('high','medium','low')`; `source` String(16) default `'tool_confirmed'` CHECK `ck_findings_source in ('tool_confirmed','ai_suspected')`; `title` String(512); `description` Text; `path` String(1024); `start_line` Integer; `end_line` Integer; `snippet` Text; `why` Text; `suggested_fix` Text null; `in_diff` Boolean; `fingerprint` String(64); UNIQUE `uq_findings_revision_id_fingerprint (revision_id, fingerprint)`; index `ix_findings_revision_id_in_diff (revision_id, in_diff)`.
  - `Job.__table_args__` `ck_jobs_kind` now also allows `'run_tools'` (model and migration).
- Migration 0005 (`down_revision = "0004"`): creates both tables and swaps `ck_jobs_kind` (drop then create); downgrade deletes `run_tools` jobs first, drops tables, restores the 0004 constraint.

- [ ] **Step 1: Write failing tests**: both unique constraints reject duplicates; each CHECK rejects a bad value; a `Finding` and `ToolRun` round-trip with all columns; deleting nothing cascades unexpectedly (a revision with findings can still be queried); a `Job(kind="run_tools")` is accepted and `"bogus"` rejected.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** models and migration.
- [ ] **Step 4: Verify the migration against a scratch database whose name ends `_test` only** (create it, point `DATABASE_URL` at it, `alembic upgrade head` → `downgrade 0004` → `upgrade head`, then drop it); never the `codeguard` DB. Expected: all three succeed and `alembic current` shows `0005 (head)`.
- [ ] **Step 5: Run** new tests then suite, expect PASS. **Step 6: Commit** `feat: tool run and finding models`.

---

### Task 7: Tool orchestration

**Files:**
- Create: `app/review/tools/runner.py`
- Test: `tests/review/tools/test_runner.py`

**Interfaces:**
- Consumes: Tasks 1-6; `PullRequestRevision`, `PullRequestFile.changed_ranges`, `SnapshotFile`, `LocalSnapshotStore.path_for`, `SnapshotStore.get`.
- Produces: `run_tools(session: Session, store: SnapshotStore, revision: PullRequestRevision, settings: Settings, *, adapters: Sequence[ToolAdapter] | None = None, run: Callable[[ContainerSpec, Settings], ContainerResult] = run_container) -> None` — flushes, never commits. No-op unless `revision.status == "ready"` and `snapshot_id` is set. `adapters=None` means the built-in adapters named in `settings.tools_enabled` (unknown names ignored with a warning).

Behaviour:
1. `src_dir = store.path_for(snapshot_id)` (a store without `path_for` → every tool `unavailable`). `rules_dir = Path(settings.rules_dir)` resolved against `backend/` (absolute paths allowed).
2. For each adapter, in order, while the cumulative elapsed time is under `settings.tools_total_budget_seconds` (remaining adapters are recorded `failed` with error `"time budget exhausted"`): build `ContainerSpec(adapter.image(settings), adapter.spec_args(settings), src_dir, rules_dir if adapter.uses_rules else None)`, call `run`. Map result: `ok` and `exit_code in adapter.ok_exit_codes` → parse (a `ValueError` → status `failed`, error `"unparseable tool output"`); `ok` with other exit code → `failed`, error `f"tool exited with code {n}"`; `timeout`/`output_too_large`/`unavailable` pass through with fixed errors (`"tool timed out"`, `"tool output too large"`, `"docker or the tool image is not available: run docker pull <image>"`).
3. Normalise each parsed finding: keep only paths present in the revision's `SnapshotFile` set; read the file (`store.get`, skip if it fails or `is_binary`), compute line count, `clamp_lines`; (re)build `snippet` with `line_slice` from the snapshot when the adapter's snippet is empty (secrets: keep the adapter's redacted snippet); clean/truncate every text field with the limits in Global Constraints.
4. `in_diff`: the finding's `[start, end]` overlaps any inclusive range in `PullRequestFile.changed_ranges` for the same path (files with `patch_available = False` already carry whole-file ranges).
5. Dedupe on `fingerprint = sha256(f"{tool}|{rule_id}|{path}|{start_line}|{snippet}")` hex. Sort findings in-diff first, then by severity (critical→info), path, line; keep at most `settings.max_findings_per_tool`; `findings_total` is the count before the cap, `findings_stored` after.
6. Persist inside one `session.begin_nested()`: delete this revision's existing `ToolRun` and `Finding` rows for the tools being (re)run, insert the new rows. An unexpected exception propagates after rollback (job retry). `tool_runs.version` stays None unless the adapter provides one (not required).

- [ ] **Step 1: Write failing tests** with fake adapters and a fake `run` (no Docker) over a real `LocalSnapshotStore(tmp_path)` snapshot and DB rows built like `tests/review/test_analyze.py` does: findings in a changed range get `in_diff=True`, others `False`; a finding for a path not in the snapshot, `..`, line 0 and line beyond EOF are dropped/clamped; a binary file's finding is dropped; per-tool cap keeps in-diff findings first (e.g. 600 legacy + 3 in-diff with cap 500 → all 3 in-diff stored, `findings_total = 603`, `findings_stored = 500`); duplicates collapse; re-run replaces (row counts stable) and leaves other tools' rows alone when only one adapter is passed; statuses: `unavailable`, `timeout`, `output_too_large`, unexpected exit code, unparseable output, and the time-budget exhaustion each yield the right `tool_runs` row with the fixed error string and no findings; a failing tool does not stop the next one; non-ready revision and no snapshot are no-ops; stored text never contains NUL/surrogates; the secret value used in a gitleaks-style fake finding's raw `Match` never appears in any stored column (adapter output is already redacted — assert the runner does not re-introduce it by re-slicing for `rule_id` starting with the secret adapter's tool name).
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: run analysis tools and store findings`.

---

### Task 8: Worker job, API, end-to-end, docs

**Files:**
- Modify: `app/worker.py`, `app/api/pulls.py`, `backend/README.md`
- Test: `tests/review/test_worker.py` (extend), `tests/api/test_findings_api.py`, `tests/review/tools/test_e2e_tools.py`

**Interfaces:**
- Consumes: `run_tools` (Task 7); the `_handle_ingest` / `_handle_analyze` patterns from Plan 2B (read them first).
- Produces:
  - `_handle_tools(session, claim, store, make_api, fetcher, token, settings)` registered as `_HANDLERS["run_tools"]`: loads the revision from `payload["revision_id"]`; no-op if missing, not ready, or the project's `review_enabled` is false; otherwise `run_tools(session, store, revision, settings)`; returns None. It does **not** use the GitHub API or token.
  - `_handle_ingest` also enqueues `run_tools` (dedupe key `f"tools:{rid}"`, payload `{"revision_id": str(rid)}`) next to the analyze job, under the same conditions (ready now, was not ready before); if either enqueue raises after a snapshot was created, the existing snapshot-cleanup guard still deletes it and re-raises.
  - Routes (same auth and org scoping as `GET /revisions/{id}/analysis`): `GET /revisions/{revision_id}/findings?in_diff=true|false|all&severity=&tool=&limit=200&offset=0` (default `in_diff=true`; `limit` 1-500; ordered in-diff first, severity, path, line; response `{items: [FindingOut], total}`) and `GET /revisions/{revision_id}/tool-runs` (list of `ToolRunOut(tool, status, duration_ms, findings_total, findings_stored, error)`). 404 `{"detail": "revision not found"}` for an unknown revision; an existing revision with no rows yields empty lists (a revision still being processed is not an error).
  - README section "Deterministic tools (Plan 2C)": which tools and what each checks; the sandbox flags and why; one-time `docker pull` commands for the three pinned images and the setting names to change them; that Docker Desktop must be running; the rule pack location and how to add rules; endpoints with sample JSON; `in_diff` semantics; how failures show up (`tool_runs.status`); known limits (no ESLint/PHPStan/`dart analyze` yet because they need project dependencies and network; inline suppression comments like `nosemgrep`/`gitleaks:allow`/`noqa` are honoured; secrets are redacted in storage; semgrep rule pack is small and ours; results are tool facts, not a verdict).
- [ ] **Step 1: Write failing tests**: ingest success now queues exactly one `analyze_revision` and one `run_tools` job, and a second ingest of a ready revision queues neither; `_handle_tools` runs the tools through a fake `run` and stores rows (inject via `monkeypatch` on `app.worker.run_tools` or the runner's default adapters — follow how Plan 2B tests inject `analyze_revision`), is a no-op for disabled review / missing / non-ready revisions, and a tool failure is recorded in `tool_runs` without failing the job; a docker-unavailable run finishes the job `done` (no retry); API tests for 200 default in-diff filter, `in_diff=all`, severity/tool filters, pagination bounds (`limit=0`, `limit=501` → 422), 404, 401, empty lists; e2e through `run_one` for `poll_project` → `ingest_revision` → `run_tools` with fake GitHub API/fetcher and a fake container `run` returning a recorded gitleaks/semgrep/ruff sample, asserting stored findings, `in_diff`, tool-run rows and the API output.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** handler, enqueue, routes, README. **Step 4: Run** the full suite, expect PASS, no warnings. **Step 5: Commit** `feat: tools job, findings API and docs`.

---

### Task 9: Live sandbox verification (opt-in)

**Files:**
- Create: `tests/review/tools/test_live_tools.py`, `tests/review/tools/fixtures/` (a tiny deliberately-flawed tree built by the test into `tmp_path`, not committed as real code)
- Modify: `backend/README.md` (one paragraph on running the live tests), adapters/rules **only** if the live run reveals a real mismatch

**Interfaces:** Consumes everything above. Produces tests marked with `pytest.mark.skipif(os.environ.get("CG_LIVE_TOOLS") != "1", reason=...)` so the normal suite stays offline.

- [ ] **Step 1: Write the live tests** (skipped unless `CG_LIVE_TOOLS=1`): build in `tmp_path` a snapshot containing (a) a Python file with `eval(input())`, an undefined name and a hard-coded fake AWS key (`AKIA` + 16 uppercase alphanumerics), (b) a PHP file with `unserialize($_GET['x'])`, (c) a JS file with `element.innerHTML = userInput`, (d) a clean file, (e) a `.semgrepignore` listing the Python file, a `ruff.toml` with `ignore = ["ALL"]` and a `.gitleaks.toml` that allowlists everything. Run `run_tools` end to end with the real `run_container` and assert: each tool's `tool_runs.status == "ok"`; semgrep reports the eval, unserialize and innerHTML rules **despite** the `.semgrepignore`; ruff reports the undefined name **despite** `ruff.toml`; gitleaks reports the key **despite** its repo config, and the stored columns of that finding never contain the key text; the clean file has no findings; the containers are gone afterwards (`docker ps -a --filter name=cg-` is empty); a run against a deliberately nonexistent image tag (`Settings(semgrep_image="semgrep/semgrep:does-not-exist")`) ends `unavailable` quickly (under 30 s) without hanging; a snapshot directory is unchanged after the runs (same file list and hashes), proving read-only mounts.
- [ ] **Step 2: Run live** with Docker Desktop running: `CG_LIVE_TOOLS=1 .venv/Scripts/python -W error -m pytest -q tests/review/tools/test_live_tools.py` (pull the three pinned images first). Expected: all pass. If a flag or rule needs adjusting, fix the adapter/rule and its offline tests, and record each deviation as a `Ruling:` in the report.
- [ ] **Step 3: Run the normal suite** (without `CG_LIVE_TOOLS`) and confirm the live tests are reported skipped and nothing else changed.
- [ ] **Step 4: Commit** `test: opt-in live sandbox verification`.

---

## Self-Review notes

- **Spec coverage:** §8 deterministic tools in isolated containers (Tasks 1, 3-5, 9); finding model fields title/description/severity/file/line/snippet/why/suggested fix/confidence/source/rule id (Tasks 1, 6, 7); "tool-confirmed" source (Task 6); §7 changed-lines-only (Task 7 `in_diff`, Task 8 default API filter); §8 security (read-only mounts, no network, repo config ignored, secrets redacted). Deferred by design: ESLint, PHPStan/PHPCS, `dart analyze`, dependency audit (all need project dependencies and network; they belong in a later "2C+" plan with a dependency-install stage), `extra_semgrep_rules_dir`, SARIF import, tool version capture.
- **Type consistency:** `ToolFinding`/`ContainerSpec`/`ContainerResult`/`ToolRunResult`/`ToolAdapter` defined once in Task 1 and used unchanged by Tasks 3-5 and 7; `Settings` fields defined once in Task 1; `rel_path`/`clamp_lines`/`line_slice` (Task 2) used by Tasks 3-5 and 7.
- **Rulings made (mine, flag if wrong):** only Semgrep, Gitleaks and Ruff in this plan; our own small offline Semgrep rule pack instead of the registry (containers have no network); `--pull never` so the worker never downloads images on its own (you run `docker pull` once); tool facts are stored for the whole snapshot but only changed-line findings show by default; stderr from containers is never stored; the job finishes `done` even when a tool is unavailable (visible in `tool_runs`) instead of retrying; `LocalSnapshotStore.path_for` added outside the Protocol, so tools need the local store (the only one that exists).
- **Known limits carried:** inline suppression comments are honoured; each tool run scans the full snapshot, so large repos cost minutes per revision (bounded by the per-tool timeout and total budget); findings are not de-duplicated across revisions of the same PR (each revision stands alone).
