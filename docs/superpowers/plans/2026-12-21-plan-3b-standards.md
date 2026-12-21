# Plan 3B — Standards Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the owner coding standards that the review actually enforces: starter rule packs per ecosystem that the owner adopts, editable organisation rules with per-project overrides, **executable** rules (Semgrep, results are tool-confirmed) and **guidance** rules (judged by the AI, results are AI-suspected), suggestions the owner accepts or rejects, and nothing enforced until the owner turns it on.

**Architecture:** Rules live in the database (`standard_rules`). The effective rule set for a project is the organisation defaults overridden by project rows (same key). Executable rules are rendered into canonical single-rule Semgrep YAML files in a throwaway directory that the tool runner mounts read-only next to the built-in rule pack; their findings flow through the existing `Finding` pipeline (`rule_id = standards.<key>`, severity from the rule). Guidance rules are added to the AI system prompt; the AI may cite a rule key and the validator checks it against the active guidance rules. Suggestions are stored as inactive rules (`status = suggested`) until the owner accepts them.

**Tech Stack:** Python 3.13 venv, `pyyaml` (promoted from dev to runtime dependency), SQLAlchemy/Alembic, existing Semgrep sandbox, review job (Plans 2A-3A).

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§7 "Standards: none exist today. Provide starter packs, draft-from-codebase suggestions the lead accepts/rejects, org defaults + project overrides, PR review flags only changed lines, legacy debt only in codebase scans"; §8b "Standards rules are two kinds: executable (backed by a linter/Semgrep config → tool-confirmed) and guidance (free text the AI judges → always AI-suspected). The standards editor stores both; generating Semgrep rules from text is out of v1"; §4 anti-goals: no noise, no finding without evidence). Overview: `docs/superpowers/plans/2026-11-30-plan-3-overview.md`.

## Global Constraints

- Run tests from `D:/codeguard/backend` with `.venv/Scripts/python -W error -m pytest -q tests` (plain `pytest .` breaks on leftover `backend/snapshots/*/tests`). Baseline: 2677 passed, 22 skipped. DB tests use Postgres on 127.0.0.1:5433 (`docker start codeguard-postgres-1` if connections time out); test DB names end `_test`.
- **Nothing is enforced until adopted.** A project with no active standard rules behaves exactly as today (no extra Semgrep config, unchanged AI prompt). Starter packs are *copied* into the organisation's rules only by an explicit owner call; they are never applied implicitly.
- **Rule text is owner-authored but not trusted blindly:** keys, titles, guidance text and Semgrep YAML are validated and size-bounded on every write; the canonical Semgrep YAML is *rebuilt* from validated fields (never the owner's raw YAML written through); the rule `id`, `message` and `metadata` are forced by us. No YAML loader other than `yaml.safe_load`; no execution; the rule is only ever read by Semgrep inside the sandbox.
- **Semgrep rule allow-list** (executable rules): top-level keys `languages`, `pattern`, `patterns`, `pattern-either`, `pattern-regex`; inside `patterns`/`pattern-either` only `pattern`, `pattern-not`, `pattern-inside`, `pattern-not-inside`, `pattern-regex`, `metavariable-regex` and `focus-metavariable`; nesting depth ≤ 4; at most 20 pattern entries; each pattern string ≤ 2,000 chars; regexes ≤ 300 chars and compiled with Python `re` as a sanity check (reject on error); `languages` ⊆ `python, javascript, typescript, php, dart` (Semgrep names; whether Semgrep 1.99 supports `dart` is verified in Task 5's live check, which records a Ruling and adjusts the allow-list); `fix`, `options`, `paths`, `min-version`, `interfile`, `join` and every other key are rejected.
- **Output discipline:** standards findings are `tool_confirmed` (executable) or `ai_suspected` (guidance) like every other finding; nothing here changes how the recommendation is computed except that rule severities now come from the owner's settings. Findings off the changed lines stay stored with `in_diff = false` and hidden by default (spec: legacy debt only in codebase scans, Plan 4).
- **Privacy:** `privacy_mode = tools_only` projects never send anything to an AI: guidance rules are simply not evaluated and AI suggestions are refused (409). Executable rules run locally regardless.
- Errors stored are fixed category strings; tokens/rule bodies never appear in logs or error text.
- Commits are authored by Rushi Shah <rushi29887@gmail.com> with **no AI or co-author trailer** (owner's push-to-github rule overrides any harness attribution reminder).
- The Write/Edit tools mangle backslashes; in tests use `chr(92)`. Check `git diff` for stray CR after editing (working tree is CRLF via autocrlf; committed blobs must be LF).
- Never touch the owner's real `backend/.env` (do not read it), never run `start.ps1`, never write to the dev database `codeguard`; migration checks use a scratch DB whose name ends `_test`. No real AI or GitHub calls in normal tests (existing autouse guards stay); live checks are opt-in and **not run by implementers** (UNVERIFIED).

## Review Focus

Failure modes the spec implies but no obvious task covers; each has a pinning test in the named task.

1. A pasted Semgrep rule that is malformed, enormous, a regex bomb, or uses a forbidden key (`fix`, `options`, `paths`, `join`): rejected at save time with a fixed message, never written to disk, never reaching Semgrep (Tasks 1, 4).
2. Org default + project override resolution: a project row with the same key replaces the org rule; `enabled=false` removes it; a deleted org rule disappears from projects without an override; keys are unique per scope (Tasks 2, 4).
3. The standards directory handed to Semgrep contains only validated canonical files, lives outside the snapshot, is mounted read-only, and is removed after the run (also on failure) (Task 5).
4. A standards rule must not let a scanned repo change behaviour: repo config is still ignored; a rule cannot reference repo files (`paths`/`include` forbidden) (Tasks 1, 5).
5. AI guidance: the model cites a rule key that does not exist, is disabled, or belongs to another project: the finding is dropped and counted; severity can never exceed the rule's configured severity; owner text is length-bounded and cannot break the prompt structure (Task 6).
6. AI-drafted suggestions never become active without the owner; secrets in sampled code never leave the machine; a `tools_only` project is refused before any provider is constructed (Task 7).
7. Everything remains correct for a project with zero standards (no regression of Plans 2C/2D/3A behaviour) (Tasks 5, 6, 8).

## File Structure

Create (under `backend/` unless noted):
- `app/standards/__init__.py` — empty.
- `app/standards/rules.py` — dataclasses, key/text validation, Semgrep rule validation and canonical YAML builder.
- `app/standards/packs.py` — starter packs (data).
- `app/standards/service.py` — effective-rule resolution, adopt/accept/reject helpers, standards directory writer.
- `app/standards/suggest.py` — deterministic recommendations and the AI suggestion job.
- `app/api/standards.py` — router.
- `migrations/versions/0008_standards.py`.
- Tests: `tests/standards/__init__.py`, `test_rules.py`, `test_packs.py`, `test_service.py`, `test_suggest.py`, `test_live_standards.py` (opt-in), `tests/test_models_standards.py`, `tests/api/test_standards_api.py`, `tests/review/test_standards_pipeline.py`, `tests/review/ai/test_standards_guidance.py`.

Modify: `pyproject.toml` (pyyaml → runtime), `app/config.py`, `app/models.py`, `app/main.py` (mount router), `app/review/tools/types.py`, `sandbox.py`, `runner.py`, `semgrep.py`, `app/review/ai/{prompt,validate,context?}.py`, `app/review/reviewer.py`, `app/worker.py`, `tests/conftest.py`, `backend/README.md`.

---

### Task 1: Rule schema, validation and canonical Semgrep YAML

**Files:**
- Modify: `pyproject.toml` (move `pyyaml>=6` to runtime `dependencies`; keep it importable in dev; reinstall)
- Create: `app/standards/__init__.py`, `app/standards/rules.py`
- Test: `tests/standards/__init__.py`, `tests/standards/test_rules.py`

**Interfaces (produced):**
- Constants: `SEVERITIES = ("critical","high","medium","low","info")`, `ECOSYSTEMS = ("python","js_ts","php","dart")`, `KINDS = ("executable","guidance")`, `KEY_RE` (`^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$`), limits `TITLE_MAX=120`, `GUIDANCE_MAX=1500`, `WHY_MAX=500`, `SEMGREP_YAML_MAX=8000`.
- `class RuleError(ValueError)` with a fixed `code` attribute (`bad_key`, `bad_title`, `bad_severity`, `bad_ecosystem`, `bad_guidance`, `bad_yaml`, `forbidden_key`, `too_large`, `bad_pattern`, `bad_regex`, `bad_language`) and a fixed message — never echoing the offending text.
- `validate_rule_fields(*, key, title, kind, ecosystem, severity, guidance, semgrep_yaml) -> ValidatedRule` — enforces: key matches `KEY_RE`; title non-empty ≤120 (no NUL/newline); severity/ecosystem/kind in the enums; `guidance` required for `kind == "guidance"` (non-empty ≤1500, NUL-free); for `kind == "executable"` `semgrep_yaml` required and passes `validate_semgrep_rule`; `guidance` optional (≤500, used as the finding's "why").
- `validate_semgrep_rule(text: str) -> dict` — `yaml.safe_load` of ≤8,000 chars (anchors/aliases/tags rejected: reject any document whose loaded structure is not plain dict/list/str/int/bool — and reject if the text contains `&`/`*` YAML anchor syntax at line start or `!!` tags); must be a mapping with exactly the rule body keys from the Global Constraints allow-list; returns the validated body (without `id`, `message`, `severity`, `metadata`, which the owner may not supply — if present they are ignored only when equal to ours? NO: reject them with `forbidden_key`).
- `build_semgrep_yaml(rule: ValidatedRule) -> str` — canonical single-rule file: `rules: [{id: "standards.<key>", message: <title>, severity: <ERROR|WARNING|INFO by mapping critical/high→ERROR, medium→WARNING, low/info→INFO>, languages: ..., <pattern keys>, metadata: {severity: <ours>, confidence: "medium", why: <guidance or title>, category: "standard", fix: ""}}]` serialised with `yaml.safe_dump(..., sort_keys=True, default_flow_style=False)`; deterministic; deserialises back to the same structure; always passes `validate_rendered(yaml_text)` (a second structural check used by Task 5 before mounting).
- `ValidatedRule` frozen dataclass: `key, title, kind, ecosystem, severity, guidance, semgrep_body (dict | None)`.

- [ ] **Step 1: Write failing tests**: key table (valid/invalid incl. uppercase, spaces, `..`, 1-2 chars, 64+ chars, unicode lookalikes); each forbidden top-level key (`fix`, `options`, `paths`, `min-version`, `interfile`, `join`, `id`, `message`, `severity`, `metadata`, `mode`, `taint`... anything not allow-listed) → `forbidden_key`; nesting depth 5 → `bad_pattern`; 21 patterns → `bad_pattern`; 2,001-char pattern; regex > 300 chars and an invalid regex → `bad_regex`; unsupported `languages`; empty `languages`; YAML with anchors/aliases/tags (`&a`, `*a`, `!!python/object:os.system`) → `bad_yaml` and never executes (assert `yaml.safe_load` only); 8,001 chars → `too_large`; NUL; non-mapping top level; duplicate keys; messages never contain the input text (assert on a hostile string); `build_semgrep_yaml` golden output for one rule per severity mapping; round-trip: `yaml.safe_load(build_semgrep_yaml(r))` equals the expected dict; id is always `standards.<key>` even if the YAML tries to set another (rejected earlier); output is deterministic across calls; a guidance rule needs no semgrep fields and `build_semgrep_yaml` refuses it (`ValueError`).
- [ ] **Step 2: Run** `.venv/Scripts/python -W error -m pytest -q tests/standards`, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite, expect PASS.
- [ ] **Step 5: Commit** `feat: standard rule validation and canonical semgrep rendering`.

---

### Task 2: Models and migration

**Files:**
- Modify: `app/models.py`
- Create: `migrations/versions/0008_standards.py`
- Test: `tests/test_models_standards.py`

**Interfaces (produced):** model `StandardRule`, table `standard_rules` (follow `_Common`, naming and migration style of 0007): `project_id` UUID FK `projects.id` NULL (NULL = organisation default) indexed; `key` String(64); `title` String(120); `kind` String(16) CHECK `ck_standard_rules_kind in ('executable','guidance')`; `ecosystem` String(16) CHECK `ck_standard_rules_ecosystem in ('python','js_ts','php','dart')`; `severity` String(16) CHECK `ck_standard_rules_severity in ('critical','high','medium','low','info')`; `guidance` Text NULL; `semgrep_yaml` Text NULL; `enabled` Boolean default True; `status` String(16) CHECK `ck_standard_rules_status in ('active','suggested','rejected')` default `active`; `origin` String(16) CHECK `ck_standard_rules_origin in ('starter','custom','suggested')`; `pack` String(64) NULL (starter pack id the rule came from); `updated_at` DateTime(timezone=True). Uniqueness: **partial unique indexes** `uq_standard_rules_org_key (organization_id, key) WHERE project_id IS NULL` and `uq_standard_rules_project_key (project_id, key) WHERE project_id IS NOT NULL` (Postgres partial unique indexes; the model declares them with `postgresql_where`). CHECK `ck_standard_rules_kind_fields`: executable ⇒ `semgrep_yaml IS NOT NULL`; guidance ⇒ `guidance IS NOT NULL`. Job kinds: `ck_jobs_kind` also allows `'suggest_standards'`. Migration 0008 (`down_revision = "0007"`): creates the table, indexes and constraints, swaps `ck_jobs_kind`; downgrade deletes `suggest_standards` jobs first, drops indexes then table, restores the 0007 set exactly.

- [ ] **Step 1: Write failing tests**: both partial unique indexes (same key allowed once org-level and once per project; duplicates rejected at each scope); every CHECK accepts good values and rejects bad ones; the kind/fields CHECK; defaults (`enabled`, `status`); FK to projects; `Job(kind="suggest_standards")` accepted, bogus rejected.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Verify the migration on a scratch database whose name ends `_test` only** (confirm via `get_settings().database_url` with `DATABASE_URL` set in the process environment; never read `.env`; never `codeguard`): `upgrade head` → seed a job and rules → `downgrade 0007` → `upgrade head`; drop the scratch DB.
- [ ] **Step 5: Run** new tests then the full suite. **Step 6: Commit** `feat: standard rule model`.

---

### Task 3: Starter packs

**Files:**
- Create: `app/standards/packs.py`
- Test: `tests/standards/test_packs.py`

**Interfaces (produced):** `Pack(id: str, ecosystem: str, title: str, description: str, rules: tuple[PackRule, ...])`, `PackRule(key, title, kind, severity, guidance, semgrep_yaml, sample_bad: str | None, sample_good: str | None)` frozen dataclasses; `PACKS: dict[str, Pack]` with ids `python-core`, `js_ts-core`, `php-core`, `dart-core`; `get_pack(pack_id) -> Pack | None`; `pack_summaries() -> list[dict]` (id, ecosystem, title, description, rule_count, executable_count).

Content (write the real rules; keep them high-signal, low-noise — owner-adoptable defaults, severities mostly `medium`/`low`): per pack 5-8 rules mixing both kinds, e.g. **python-core**: executable `no-bare-except`, `no-mutable-default-args`, `no-assert-in-production-paths`? (skip noisy), `no-print-statements` (low), `no-todo-without-ticket`? (regex, info); guidance `functions-have-single-purpose`, `public-functions-have-type-hints`, `errors-are-not-swallowed`, `no-secrets-in-code`. **js_ts-core**: executable `no-console-log` (low), `no-var`, `no-double-equals`? (medium), `no-empty-catch`; guidance `async-errors-are-handled`, `components-are-small`, `no-any-without-reason`. **php-core**: executable `no-var-dump`, `no-error-suppression-operator` (`@$x`), `no-short-open-tags`? (skip) `no-direct-superglobal-use-outside-request-layer` (info); guidance `use-prepared-statements`, `validate-request-input`, `follow-psr-12-naming`. **dart-core**: executable `no-print-in-lib` (low); guidance `dispose-controllers`, `avoid-business-logic-in-widgets`, `null-safety-no-bang-without-check`. Every executable rule's `semgrep_yaml` is a rule body per Task 1's allow-list; every executable rule carries `sample_bad`/`sample_good` source strings in its language.

- [ ] **Step 1: Write failing tests**: every pack id/ecosystem valid; every rule passes `validate_rule_fields`; keys unique within a pack; every executable rule builds canonical YAML that passes `validate_rendered`; every executable rule has both samples (non-empty) and the bad sample is not identical to the good one; guidance rules have non-empty bounded guidance; no rule text contains the words "safe"/"approved"/"LGTM" (they will be shown in review output) — case-insensitive check; severities within the enum; counts per pack within 4-10; `pack_summaries` shape.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** (the executable rules' correctness against real Semgrep is verified live in Task 5, Step 6 — note in the report which rules were verified). **Step 4: Run** new tests then the full suite.
- [ ] **Step 5: Commit** `feat: starter standards packs`.

---

### Task 4: Service and API

**Files:**
- Create: `app/standards/service.py`, `app/api/standards.py`
- Modify: `app/main.py` (include the router; read how `pulls.router` is mounted), `tests/conftest.py` only if a guard is needed
- Test: `tests/standards/test_service.py`, `tests/api/test_standards_api.py`

**Interfaces (produced):**
- `effective_rules(session, project: Project, *, kinds: Collection[str] | None = None) -> list[StandardRule]` — org-level rules of the project's organisation (project_id NULL) overridden by project rows with the same key; keeps only `status == "active"` and `enabled`; stable order by (ecosystem, key); a project override row with `enabled=False` removes the key; only rules whose ecosystem is in the project's detected ecosystems are returned **when the project has a latest snapshot with `stack.ecosystems`** — otherwise all ecosystems (documented; avoids applying PHP rules to a Python project).
- `adopt_pack(session, organization_id, pack_id, *, now) -> AdoptResult(created: int, skipped: int)` — copies the pack's rules into the organisation level (origin `starter`, `pack = pack_id`, `status active`, `enabled True`); keys that already exist at org level are skipped (never overwritten).
- Router `/standards` (auth + org scoping exactly like the existing routers; read `app/api/pulls.py` for the dependency/`get_or_create_default_org` pattern):
  - `GET /standards/packs` → pack summaries.
  - `POST /standards/packs/{pack_id}/adopt` → `{created, skipped}` (404 unknown pack).
  - `GET /standards?project_id=<uuid>&include=all|effective` → rules (org scope when no project; with `project_id` returns the project's rows plus, for `include=effective`, the resolved set with a `scope` field `org|project`); `RuleOut(id, project_id, key, title, kind, ecosystem, severity, guidance, semgrep_yaml, enabled, status, origin, pack, updated_at)`.
  - `POST /standards` body `RuleIn(project_id: UUID | None, key, title, kind, ecosystem, severity, guidance, semgrep_yaml, enabled=True)` (extra forbidden) → validates through `validate_rule_fields` (422 with `{"detail": <fixed message>, "code": <RuleError.code>}`); 409 `{"detail": "key exists"}` on the unique index; origin `custom`.
  - `PUT /standards/{rule_id}` (same body minus `key`/`project_id`; re-validates), `PATCH /standards/{rule_id}` body `{enabled?: bool, severity?: str}` (small toggle), `DELETE /standards/{rule_id}` (hard delete of custom/suggested; starter-origin rules may be deleted too).
  - `POST /standards/{rule_id}/accept` (suggested → active) and `POST /standards/{rule_id}/reject` (suggested → rejected); 409 when not `suggested`.
  - `POST /standards/validate` body `{kind, semgrep_yaml?, guidance?}` → `{ok: true, canonical_yaml?: str}` or 422 as above (a dry run; never writes).
  - `POST /projects/{project_id}/standards/override` body `{key, enabled?: bool, severity?: str}` → creates/updates the project-level override row cloned from the org rule (404 when no org rule with that key).
- All writes set `updated_at` (UTC aware) and are org-scoped (a rule id from another organisation → 404).

- [ ] **Step 1: Write failing tests**: `effective_rules` — org only; project override replaces; project `enabled=False` removes; disabled org rule absent; `suggested`/`rejected` absent; ecosystem filter by detected stack and fallback to all when no snapshot; ordering; `kinds` filter; `adopt_pack` creates all, second adopt skips all, never overwrites an edited rule; API matrix: every route happy path with exact response key sets, validation 422 table (reusing Task 1's hostile inputs, assert `code` and that the response never echoes the input), 409s, 404s incl. cross-org, 401, accept/reject state machine, PATCH validation, override creation/update, `validate` dry run writes nothing (row counts), no `organization_id` leak in responses.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite. **Step 5: Commit** `feat: standards service and api`.

---

### Task 5: Executable rules in the tool pipeline

**Files:**
- Modify: `app/review/tools/types.py`, `app/review/tools/sandbox.py`, `app/review/tools/runner.py`, `app/review/tools/semgrep.py`, `app/standards/service.py` (add the directory writer)
- Test: `tests/review/test_standards_pipeline.py`, `tests/standards/test_live_standards.py` (opt-in)

**Interfaces:**
- `ContainerSpec` gains `standards_dir: Path | None = None` mounted read-only at `/standards` (same validation as `rules_dir`: no comma/quote/CR/LF/NUL in the path).
- `ToolAdapter` gains optional `standards_args: tuple[str, ...] = ()`; the Semgrep adapter sets `("--config", "/standards")`. The runner inserts those args immediately before the final `/src` argument **only when** a standards dir exists for this run.
- `service.write_standards_dir(session, project, parent: Path) -> Path | None` — creates a fresh temp directory under `parent` (a configured scratch root: `settings.standards_tmp_dir`, default `standards-tmp` relative to `backend/`, created if missing, **never inside the snapshot store**), writes one file per active executable effective rule named `<key>.yml` containing `build_semgrep_yaml` output re-validated with `validate_rendered` (a rule that fails re-validation is skipped and counted), returns the directory or `None` when there are no executable rules (or `settings.standards_enabled` is false); permissions: files written, directory world-readable for uid 65534 (document/verify on Windows+Docker Desktop); the caller removes the directory in a `finally`.
- `run_tools(...)` calls the writer once per run (outside the DB savepoint, after data load and before the first container), passes `standards_dir` to adapters that declare `standards_args`, and always cleans up. Findings returned by Semgrep with `rule_id` starting `standards.` already normalise through the existing `codeguard.`/`check_id` handling — **extend the Semgrep adapter's id normalisation to also keep the `standards.` segment** (observe the real `check_id` shape live: `rules.<dir>.standards.<key>` expected; if the config-path prefix differs, normalise to the part starting at `standards.`); severities come from `extra.metadata.severity` (ours).
- Settings: `standards_enabled: bool = True`, `standards_tmp_dir: str = "standards-tmp"`.
- Stats: `ToolRun.error` unchanged; add `stats`-free behaviour: if any standards rule was skipped at render time the Semgrep `tool_runs` row keeps `ok` (no new column) and a log line records counts.

- [ ] **Step 1: Write failing tests** (fake `run`, real DB rows, real temp dirs): no executable rules → spec has no `standards_dir`, args unchanged, no directory created; with two active rules (one org, one project override with a different severity) → the fake `run` receives a `standards_dir` that exists at call time and contains exactly two valid canonical files named `<key>.yml`, args end with `--config /standards /src`, the directory is gone afterwards (also when `run` raises); a disabled/suggested/rejected rule is not written; `settings.standards_enabled=False` writes nothing; a corrupted stored rule (invalid YAML in the DB) is skipped and does not break the run; cleanup failure does not raise; path validation errors for odd `standards_tmp_dir`; the Semgrep parser maps a recorded `check_id` like `rules.semgrep.standards.no-bare-except`/`tmp.standards.x` to rule id `standards.x`, severity from metadata, and findings land `tool_confirmed`; an executable rule finding on a changed line is `in_diff=True` and off-diff `False` (existing logic); zero-standards run output is byte-identical to the previous behaviour (regression: re-run an existing Plan 2C runner test unchanged).
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite.
- [ ] **Step 5: Live check (opt-in, run by the implementer because Docker and the pinned Semgrep image are already on the machine; use `CG_LIVE_TOOLS=1`):** extend `tests/standards/test_live_standards.py` (skipped unless `CG_LIVE_TOOLS=1`, same style as `tests/review/tools/test_live_tools.py`) to run every **executable starter-pack rule** in the real sandbox against its `sample_bad` (must produce a finding with rule id `standards.<key>`) and `sample_good` (must produce none), and one project-override severity case; record per rule PASS/FAIL in the report and fix the rule YAML (not the test) where a rule does not fire or over-fires; record any language/id-format surprises (e.g. Dart) as `Ruling:` lines and adjust the allow-list/pack accordingly. Confirm `docker ps -a --filter name=cg-` is empty afterwards.
- [ ] **Step 6: Commit** `feat: run owner standards through the semgrep sandbox`.

---

### Task 6: Guidance rules in the AI review

**Files:**
- Modify: `app/review/ai/prompt.py`, `app/review/ai/validate.py`, `app/review/reviewer.py`
- Test: `tests/review/ai/test_standards_guidance.py` (+ updates to existing prompt/validate/reviewer tests only where behaviour changes, listed in the report)

**Interfaces:**
- `build_system_prompt(max_findings: int, standards: Sequence[GuidanceRule] = ()) -> str` — with no standards the output is **byte-identical** to today's prompt (regression test). With standards it appends one block: `Project standards (owner-written; apply them only to the changed lines; each issue you report for a standard must set "standard" to that rule's key; do not invent keys):` followed by up to 20 lines `- {key} [{severity}]: {guidance}` (guidance clipped to 500 chars, newlines collapsed, braces escaped for `str.format`; keys/severity from validated rows).
- `GuidanceRule(key: str, severity: str, guidance: str)` frozen dataclass (in `app/review/ai/prompt.py`).
- `OUTPUT_SCHEMA` AI-finding objects gain `"standard": {"type": "string"}` (required; empty string = none) — keep `additionalProperties: false` and all-required; update `transform_schema(OUTPUT_SCHEMA) == OUTPUT_SCHEMA` test.
- `validate_ai_output(..., standards: Mapping[str, GuidanceRule] | None = None)` — a finding with a non-empty `standard`: key must exist in `standards`, else dropped and counted `dropped_unknown_standard`; its severity is clamped to at most the rule's severity (never above); `AiFinding` gains `standard: str` (empty when none). Findings without a standard behave exactly as before.
- `reviewer.review_revision` loads `effective_rules(session, project, kinds=("guidance",))` (only when `settings.standards_enabled`), passes them to the prompt and validator, stores AI findings with `rule_id = "standard:<key>"` when `standard` is set (else `"ai:review"` as today) and `title` as given; records `stats["standards_guidance_rules"]` (count) in the review stats. `tools_only` projects: guidance is never loaded or sent (the gate already returns before context building — add a test proving the standards query is not even executed for them).

- [ ] **Step 1: Write failing tests**: prompt regression (no standards → identical bytes); with 3 rules the block lists them in key order with severities, clips long guidance, collapses newlines, escapes braces (`{x}` in guidance doesn't crash `format`), caps at 20; schema transform equality; validator: unknown key dropped + counted, disabled/other-project key unknown, known key kept and severity clamped (rule `medium` + AI `high` → `medium`), no-standard findings unchanged, `standard` missing/non-string → bad entry; reviewer: rule_id stored as `standard:<key>` for standard findings and `ai:review` otherwise, `stats["standards_guidance_rules"]`, disabled setting → no query/no block, tools_only → no query, project override disables a rule so it's absent from the prompt; the recommendation is unaffected by standards guidance (AI findings still cannot reach `request_changes`).
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite (update existing tests deliberately; list changes).
- [ ] **Step 5: Commit** `feat: guidance standards in the ai review`.

---

### Task 7: Suggestions

**Files:**
- Create: `app/standards/suggest.py`
- Modify: `app/api/standards.py`, `app/worker.py`, `tests/conftest.py`
- Test: `tests/standards/test_suggest.py`, `tests/api/test_standards_api.py` (extend), `tests/review/test_worker.py` (extend)

**Interfaces:**
- **Deterministic recommendations:** `recommend_packs(session, project) -> list[PackRecommendation]` — from the project's latest snapshot `stack.ecosystems`/`frameworks`: one recommendation per ecosystem that has a pack and is not yet adopted at org level (`reason`: fixed string like "python detected in the latest snapshot"). Route `GET /projects/{project_id}/standards/recommendations`.
- **AI-drafted suggestions (opt-in, privacy-gated):** route `POST /projects/{project_id}/standards/suggest` (202 `{queued, job_id}`; 409 `privacy mode`, `not enabled` when `settings.ai_provider` blank, `no snapshot`, `suggestion in progress` via per-project dedupe key `suggest:{project_id}`); job kind `suggest_standards` handled by `_handle_suggest` (registered in `_HANDLERS`; classification: provider errors → recorded, no retry storm — mirror the review job's AI-failure handling; fixed `last_error` strings). The job: loads the latest snapshot, builds a **bounded, redacted sample** — the file tree (paths only, ≤ 300 entries), plus up to 12 representative source files of the dominant ecosystem, each ≤ 4,000 chars (largest-but-reasonable, deterministic choice: files by size descending skipping tests/vendor/generated paths and files over 20 KB, first 12), all passed through the existing redaction (`SECRET_TOKEN_PATTERNS` regex layer and the key-block state machine from `app/review/ai/context.py` — reuse via a small public helper; if only private helpers exist add a public `redact_text(text) -> str` there without changing behaviour), wrapped in the same per-call boundary; calls the provider once with a **separate schema** (`{"rules": [{"key","title","severity","guidance","why_from_code"}]}`, ≤ 8 rules) and a system prompt that says: infer *conventions this codebase already follows consistently* and propose guidance rules for them; no security claims; one-line `why_from_code` evidence citing a file path from the sample; it never proposes executable rules (generating Semgrep from text is out of v1). Validation: keys slugified/validated through `validate_rule_fields` (kind `guidance`), duplicates of existing keys skipped, `why_from_code` must reference a path in the sample (else dropped), all text cleaned/bounded; accepted drafts are stored as `StandardRule(project_id=<project>, status="suggested", origin="suggested", enabled=False)`; usage recorded in `llm_usage` like the review does; the monthly token cap applies (reuse the reviewer's helper).
- `GET /standards?project_id=...&status=suggested` (extend the list route with an optional `status` filter) lists them; accept/reject use Task 4 routes.

- [ ] **Step 1: Write failing tests**: recommendations (python-only project → python pack recommended; adopted pack not recommended again; no snapshot → empty); suggest route matrix (202, each 409, dedupe 409, auth/404); job with a `FakeProvider` (reuse `tests/review/ai/conftest.py`): happy path stores ≤ 8 suggested rules with `enabled False`, invalid/duplicate/over-long drafts dropped and counted in the job result (log only), `why_from_code` referencing an unknown path dropped, provider failures → fixed error and no rows, budget exceeded, `tools_only` project refused at the API **and** at the job (no provider constructed — factory raises if called), the sample sent to the provider contains no raw fake secret (assemble one at runtime into a sample file and assert absence in the captured request), files over 20 KB / test paths excluded, deterministic file selection, the autouse `get_provider` guard still active in other tests; a suggested rule never appears in `effective_rules` until accepted.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then the full suite. **Step 5: Commit** `feat: standards recommendations and ai drafted suggestions`.

---

### Task 8: Documentation and end-to-end

**Files:**
- Modify: `backend/README.md`; Test: `tests/review/test_e2e_standards.py`

- [ ] **Step 1: Write the end-to-end test** (fakes as in earlier e2e tests: fake GitHub API/fetcher, fake container `run` returning a recorded Semgrep JSON containing a `standards.<key>` finding, `FakeProvider`): adopt the `python-core` pack through the API → override one rule's severity for the project and disable another → run `poll_project → ingest_revision → analyze/run_tools → review_revision` through `run_one` → assert: the Semgrep spec carried a standards directory with exactly the effective executable rules; the stored finding has `tool_confirmed`, rule id `standards.<key>`, the overridden severity, `in_diff` as expected; the AI request's system prompt contains the active guidance rules and not the disabled one; an AI finding citing a standard is stored as `standard:<key>` with clamped severity; the recommendation reflects the standards finding severity; with no standards adopted for a second project the pipeline behaves as before (assert absence of `standards_dir` and of the standards block).
- [ ] **Step 2: README section "Standards (Plan 3B)":** the two rule kinds and what each produces (tool-confirmed vs AI-suspected); starter packs and how to adopt them (`POST /standards/packs/{id}/adopt`); org defaults vs project overrides with examples; the Semgrep rule allow-list and why (security reasoning in two sentences); how to validate a rule before saving (`POST /standards/validate`); severity semantics and how they feed the recommendation; `PATCH` toggles; suggestions (recommendations vs AI drafts, privacy and cost notes, accept/reject); changed-lines-only behaviour and that legacy debt reporting arrives with the codebase scan (Plan 4); `standards_enabled`, `standards_tmp_dir` settings; known limits (executable rules only for Semgrep-supported languages — Dart note from Task 5; no autofix; guidance rules cost tokens and are advisory; no sharing of rule sets between organisations; rule edits apply to the next review/tools run, not retroactively).
- [ ] **Step 3: Run the full suite** without live flags (live tests skipped, output pristine). **Step 4: Commit** `docs: standards guide and end-to-end test`.

---

## Self-Review notes

- **Spec coverage:** starter packs (Task 3), org defaults + project overrides (Tasks 2, 4), severity per rule (Tasks 1, 2, 4, 5), executable vs guidance with tool-confirmed vs AI-suspected provenance (Tasks 5, 6), draft-from-codebase suggestions the lead accepts/rejects (Task 7), PR review flags only changed lines (existing `in_diff` default view; Task 5/8 tests), legacy debt only in scans (documented, Plan 4), "generating Semgrep rules from text is out of v1" respected (AI suggests guidance rules only). Deferred: the standards editor UI (3C), per-organisation sharing/export, autofix, linter-backed executable rules beyond Semgrep (ESLint/PHPStan need project dependencies — see Plan 2C limits), rule effectiveness analytics.
- **Type consistency:** `ValidatedRule`/`RuleError` (Task 1) used by Tasks 3-5, 7; `PackRule` (Task 3) by Tasks 4-5; `StandardRule` (Task 2) by Tasks 4-7; `GuidanceRule` (Task 6) built from `StandardRule` rows by the reviewer; Settings fields defined in the tasks that use them (Task 5) with defaults only.
- **Rulings made (mine, flag if wrong):** rules in the database (not files) so the future UI can edit them; executable rules are a restricted Semgrep subset rebuilt into canonical files (never the owner's raw YAML), `fix`/`options`/`paths` forbidden; starter packs are opt-in copies into org defaults; project overrides by key with `enabled`/`severity` only (no per-project rule bodies in v1 except by creating a project-level custom rule with a new key); ecosystem filter by detected stack; AI guidance findings cite a rule key and are clamped to the rule's severity; AI-drafted suggestions are guidance-only and disabled until accepted; `critical` is allowed as a rule severity (owner's choice) and only tool-confirmed standards can reach `request_changes`.
- **Known limits carried:** the correctness of every starter rule against real Semgrep is only as good as the Task 5 live run (opt-in, run by the implementer); AI guidance quality is unmeasured until a real key is used; Dart executable support depends on Semgrep's Dart support (to be recorded in Task 5).
