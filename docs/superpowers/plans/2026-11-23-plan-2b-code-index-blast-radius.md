# Plan 2B — Code Index and Blast Radius Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every ready PR revision, parse the head snapshot with tree-sitter, work out which symbols the PR added, changed, removed or re-signed, find who calls them, and store rule-based regression-risk evidence ("N callers, M untested") that the API can return.

**Architecture:** A new `app/review/index/` package parses PHP, JS/TS, Python and Dart files into `FileIndex` records (symbols plus name-based references) held **in memory only** per analysis. Changed symbols come from comparing head symbols against base-commit symbols (base files fetched for changed files only); callers come from name-matched references, depth 2. Fixed rules (not AI) turn that into a risk level with reasons. Only the result is stored (`revision_analyses`). A new `analyze_revision` job is enqueued when ingest succeeds.

**Tech Stack:** Python 3.13 venv (project says >=3.12), `tree-sitter` + `tree-sitter-python/-javascript/-typescript/-php/-dart` (wheels verified available for win_amd64), SQLAlchemy/Alembic, existing worker and jobs table from Plan 2A.

**Spec:** `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§8 Index, §8b Regression risk, §11 call-graph accuracy risk). Overview: `docs/superpowers/plans/2026-11-23-plan-2-overview.md`.

## Global Constraints

- Run tests from `D:/codeguard/backend` with `.venv/Scripts/python -W error -m pytest -q tests` (plain `pytest .` breaks on leftover `backend/snapshots/*/tests`). Baseline: 859 passed. DB tests use Postgres on 127.0.0.1:5433; the test DB name must end `_test`.
- Spec §8b: regression risk is computed by **fixed rules, not by the AI**; thresholds configurable; labelled best-effort. Verdict is evidence, never "safe" (§4).
- Spec §11: call-graph accuracy is best-effort. Every impact carries an `ambiguous` flag; output text says "name-matched".
- Spec §4: no findings without evidence (every impact lists file + line of each caller).
- Repo content is untrusted data: never executed, imported or `eval`'d. Parsed text is only used as strings.
- Stored/returned strings come from untrusted source: strip NUL and lone surrogates, truncate (names 255, signatures 500, paths 1024).
- Token safety from Plan 2A still holds: no token or response body in errors, `last_error` or `error` text; fixed strings or `type(exc).__name__` only.
- Tree walks must be **iterative** (explicit stack), never recursive: deeply nested source must not raise `RecursionError`.
- Commits are authored by Rushi Shah <rushi29887@gmail.com> with **no AI or co-author trailer** (owner's push-to-github rule overrides any harness attribution reminder).
- The Write/Edit tools mangle backslashes; in tests build backslashes with `chr(92)` or bytes.
- Never touch the owner's real `backend/.env`, never run `start.ps1`, never write to the dev database (use the `_test` database).

## Review Focus

Failure modes the spec implies but no obvious task covers; each has a pinning test in the named task.

1. Syntactically broken source in a changed file (tree-sitter returns a partial tree): no crash, `parse_error` set, no bogus risk "low" when nothing was parsed (Task 1, Task 10).
2. Huge or minified file, or binary content with a code extension: skipped by size cap with a count in stats, never parsed (Task 6).
3. Pathologically nested code (thousands of levels): no `RecursionError` (Tasks 2 and 3 each pin it).
4. Deleted file or deleted function that other files still call: reported `removed`, risk high (Tasks 8, 10).
5. CRLF, UTF-8 BOM, non-UTF8 bytes: line numbers stay correct, no `UnicodeDecodeError` (Task 2).
6. PR touching only docs/config (no code): risk `low` with reason "no code files changed", not `unknown` (Task 10).
7. Ubiquitous names (`get`, `__init__`, `constructor`) must not produce a wall of callers or a spurious HIGH (Tasks 9, 10).

## File Structure

Create (all under `backend/`):
- `app/review/index/__init__.py` — empty.
- `app/review/index/types.py` — `Symbol`, `Reference`, `FileIndex` dataclasses, `clean_text`.
- `app/review/index/languages.py` — extension→language map, cached tree-sitter parsers, `parse(path, data)`, iterative `walk`.
- `app/review/index/py_extract.py`, `js_extract.py`, `php_extract.py`, `dart_extract.py` — one extractor per ecosystem, each `extract(path, root, src) -> FileIndex`.
- `app/review/index/extract.py` — `extract_file(path, data)` dispatch.
- `app/review/index/build.py` — `CodeIndex`, `build_index`, `is_test_path`.
- `app/review/index/changes.py` — `ChangedSymbol`, `FileChange`, `find_changed_symbols`.
- `app/review/index/blast.py` — `Caller`, `Impact`, `blast_radius`.
- `app/review/index/risk.py` — `Risk`, `assess_risk`.
- `app/review/analyze.py` — `analyze_revision` orchestration and persistence.
- `migrations/versions/0004_revision_analysis.py`.
- Tests under `tests/review/index/` (create `__init__.py`), `tests/review/test_analyze.py`, `tests/review/test_e2e_analysis.py`, `tests/api/test_analysis_api.py`.

Modify: `pyproject.toml` (deps), `app/config.py`, `app/models.py`, `app/review/github_api.py`, `app/worker.py`, `app/api/pulls.py`, `backend/README.md`.

---

### Task 1: Dependencies, shared types, parser loader

**Files:**
- Modify: `pyproject.toml`
- Create: `app/review/index/__init__.py`, `app/review/index/types.py`, `app/review/index/languages.py`
- Test: `tests/review/index/__init__.py`, `tests/review/index/test_languages.py`

**Interfaces:**
- Produces (`types.py`):
  - `Symbol(name: str, qualname: str, kind: str, path: str, start_line: int, end_line: int, signature: str, body_hash: str, is_public: bool)` — frozen dataclass; `kind` in `function|method|class`; lines 1-based inclusive; `qualname` uses `.` for nesting (`Class.method`); `body_hash` = sha256 hex of the whitespace-collapsed symbol source text.
  - `Reference(name: str, line: int, caller: str | None, kind: str, path: str)` — frozen; `kind` in `call|import|extends`; `name` is the target's simple name; `caller` is the enclosing symbol qualname or None.
  - `FileIndex(path: str, language: str, symbols: list[Symbol], references: list[Reference], parse_error: bool)`.
  - `clean_text(value: str, limit: int) -> str` — removes NUL and lone surrogates, collapses nothing else, truncates to `limit`.
- Produces (`languages.py`):
  - `language_for(path: str) -> str | None` — returns `python|javascript|typescript|tsx|php|dart` by lower-cased extension (`.py`; `.js .jsx .mjs .cjs`; `.ts`; `.tsx`; `.php`; `.dart`), else None.
  - `ecosystem_for(language: str) -> str` — `python|js_ts|php|dart`.
  - `parse(path: str, data: bytes) -> tuple[Node, bool] | None` — `(root_node, has_error)`; None for unsupported extension; never raises on arbitrary bytes.
  - `walk(root: Node) -> Iterator[Node]` — iterative pre-order traversal.

- [ ] **Step 1: Add dependencies.** In `pyproject.toml` add `tree-sitter>=0.25`, `tree-sitter-python>=0.23`, `tree-sitter-javascript>=0.23`, `tree-sitter-typescript>=0.23`, `tree-sitter-php>=0.23`, `tree-sitter-dart>=0.1`. Install into the venv with `.venv/Scripts/python -m pip install -e .` Expected: imports `tree_sitter`, `tree_sitter_python`, `tree_sitter_javascript`, `tree_sitter_typescript`, `tree_sitter_php`, `tree_sitter_dart` all succeed. Language entry points (verified): `tree_sitter_python.language()`, `tree_sitter_javascript.language()`, `tree_sitter_typescript.language_typescript()` / `.language_tsx()`, `tree_sitter_php.language_php()`, `tree_sitter_dart.language()`; wrap with `tree_sitter.Language(...)` and `tree_sitter.Parser(lang)`.
- [ ] **Step 2: Write failing tests** in `test_languages.py`: `language_for("a/B.PY") == "python"`, `.mjs → javascript`, `.tsx → tsx`, `.txt → None`; `parse("x.py", b"def f(:\n")` returns a root with `has_error is True` and does not raise; `parse("x.py", bytes(range(256)))` does not raise; `parse("x.unknown", b"")` is None; `walk` over a 5,000-level nested expression `"(" * 5000 + "1" + ")" * 5000` in `.py` yields nodes without `RecursionError`; `clean_text("a" + chr(0) + "b" + chr(0xD800), 10) == "ab"` and `clean_text("x" * 20, 5) == "xxxxx"`. Run: expect FAIL (module missing).
- [ ] **Step 3: Implement** the three modules. Parsers are created lazily and cached per language in a module dict (tree-sitter parsers are not thread-safe; the worker is single-threaded, note this in a docstring). `walk` uses an explicit stack, children pushed in reverse so output is pre-order.
- [ ] **Step 4: Run** `.venv/Scripts/python -W error -m pytest -q tests/review/index/test_languages.py`. Expected: PASS. Then the full suite: 859 + new passed.
- [ ] **Step 5: Commit** `feat: tree-sitter parser loader and index types`.

---

### Task 2: Python extractor

**Files:**
- Create: `app/review/index/py_extract.py`
- Test: `tests/review/index/test_py_extract.py`

**Interfaces:**
- Consumes: Task 1 (`Symbol`, `Reference`, `FileIndex`, `clean_text`, `walk`).
- Produces: `extract(path: str, root: Node, src: bytes) -> FileIndex` (language `"python"`; `parse_error` is set by the caller `extract_file` in Task 6, extractors set it False).

Extraction rules (pin each with a test, source strings inline):
- Symbols: `function_definition` → `function` (or `method` when its nearest enclosing definition is a class); `class_definition` → `class`. Decorated definitions are still found. `qualname` nests with `.` (`Outer.inner`, `C.m`). `is_public` = name does not start with `_` (dunder methods such as `__init__` are **not** public). `signature` = text of the `parameters` node plus ` -> <return annotation>` when present, whitespace-collapsed. Range covers the whole definition including decorators' following `def` line (start at the `def`/`class` line).
- References (`caller` = qualname of the enclosing symbol or None): `call` node whose function is an `identifier` → name; whose function is an `attribute` → the attribute's final name; kind `call`. `import_statement` / `import_from_statement` → one `import` reference per imported name (`from a import b as c` → `b`; `import a.b` → `b`). `class X(Base, mixin.M)` → `extends` references `Base` and `M`.
- [ ] **Step 1: Write failing tests**: (a) class with method + module function + nested function gives the expected qualnames/kinds/lines; (b) `_private` and `__init__` are not public, `run` is; (c) signature `(a, b=1) -> int` normalised; (d) calls `foo()`, `obj.bar()`, `a.b.baz()` give names `foo`, `bar`, `baz` with right callers; (e) imports and extends; (f) same source with `"\r\n"` line endings and a leading UTF-8 BOM reports identical line numbers; invalid UTF-8 bytes inside a string literal do not raise; (g) `body_hash` equal for two sources differing only in whitespace/indentation of the body, different when a statement differs; (h) 3,000 nested parentheses inside one function body completes without `RecursionError`.
- [ ] **Step 2: Run** the tests, expect FAIL.
- [ ] **Step 3: Implement** `extract` with one iterative pass over `walk`-style stack that carries the enclosing-definition stack (push on entering a definition node, pop after its subtree; implement by storing `(node, scope)` pairs on the stack). Decode node text with `errors="replace"` and pass strings through `clean_text` (names 255, signature 500, path 1024).
- [ ] **Step 4: Run** the new tests then the suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat: python symbol and reference extractor`.

---

### Task 3: JavaScript / TypeScript extractor

**Files:**
- Create: `app/review/index/js_extract.py`
- Test: `tests/review/index/test_js_extract.py`

**Interfaces:**
- Consumes: Task 1. Produces: `extract(path: str, root: Node, src: bytes) -> FileIndex` handling languages `javascript`, `typescript`, `tsx` (the `language` field is taken from `language_for(path)`).

Rules:
- Symbols: `function_declaration`; `class_declaration`; `method_definition` (`method`, qualname `Class.name`); `variable_declarator` whose value is an `arrow_function` or `function_expression` (`function`, named by the declarator); TS `interface_declaration` is **not** indexed. `is_public` = declared under an `export_statement` (directly, or `export { a, b }` / `export default name` listing it), for methods: class is exported and name has no leading `_`/`#`. `signature` = `formal_parameters` text (+ return type annotation text for TS), whitespace-collapsed.
- References: `call_expression` with function `identifier` → name; `member_expression` → property name; `new_expression` → constructor identifier name (kind `call`); `import_statement` → one `import` per imported binding's original name (default import → the local name); `class_heritage`/`extends` → `extends`. `require("x")` calls are plain `call` of `require` (no special handling).
- [ ] **Step 1: Write failing tests** for each rule in all three dialects (a `.ts` sample with types, a `.tsx` sample with JSX, a `.js` sample), including: arrow function `export const f = (a, b) => a + b` is public function `f`; non-exported helper is not public; class method callers; `new Foo()`; `import {a as b} from "m"` → `a`; `extends Base`; a 4,000-deep nested array literal does not raise `RecursionError`; syntax error source returns a `FileIndex` (symbols found before the error may be present) without raising.
- [ ] **Step 2: Run**, expect FAIL.
- [ ] **Step 3: Implement** `extract` with the same scope-stack iteration pattern as Task 2.
- [ ] **Step 4: Run** new tests then suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat: javascript and typescript extractor`.

---

### Task 4: PHP extractor

**Files:**
- Create: `app/review/index/php_extract.py`
- Test: `tests/review/index/test_php_extract.py`

**Interfaces:** Consumes Task 1. Produces `extract(path, root, src) -> FileIndex` (language `php`).

Verified node names from the grammar: `function_definition`, `class_declaration`, `method_declaration` (has `visibility_modifier`), `function_call_expression`, `member_call_expression`, `scoped_call_expression`, `object_creation_expression`, `namespace_use_declaration` → `namespace_use_clause` → `qualified_name`, `require_expression`.

Rules:
- Symbols: functions (`function`), classes/interfaces/traits (`class`), methods (`method`, qualname `Class.name`). `is_public`: top-level functions and classes true; methods true unless `private` or `protected` (no modifier = public). `signature` = `formal_parameters` text (+ return type if present).
- References: `function_call_expression` name (last segment of a qualified name); `member_call_expression` method name; `scoped_call_expression` method name; `object_creation_expression` class name (kind `call`); `namespace_use_clause` → last segment (kind `import`); `base_clause`/`class_interface_clause` → `extends`. `require`/`include` produce no reference.
- Use `language_php()` (handles the `<?php` tag and inline HTML), so Blade-less plain PHP and WordPress plugin files parse. Parse error in HTML portions must not raise.
- [ ] **Step 1: Write failing tests**: class with public/private/protected/unmarked methods; top-level function; static call `A::s()`; `$o->m()`; `new B()`; `use Foo\Bar;` (backslash via `chr(92)`) → `Bar`; `extends`/`implements`; a file with leading HTML before `<?php`; 3,000 nested parentheses in one function body without `RecursionError`.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: php extractor`.

---

### Task 5: Dart extractor

**Files:**
- Create: `app/review/index/dart_extract.py`
- Test: `tests/review/index/test_dart_extract.py`

**Interfaces:** Consumes Task 1. Produces `extract(path, root, src) -> FileIndex` (language `dart`).

The `tree-sitter-dart` 0.1.0 grammar is the least proven of the five. **Step 1 is exploratory**: parse representative samples (top-level function, class with methods and a named constructor, `import 'package:x/y.dart';`, `extends`/`with`/`implements`, calls `foo()`, `a.b()`, `Foo()`), dump node types in the scratchpad, and pin the node types you find in the tests. Target behaviour:
- Symbols: top-level functions, classes (`class`), methods (`method`, qualname `Class.name`). `is_public` = name does not start with `_`. `signature` = parameter list text (+ return type text when it precedes the name).
- References: call by simple name (`foo()`, `a.b()` → `b`, `Foo()`/`new Foo()` → `Foo`), kind `call`; `import`/`export` directive → one `import` whose name is the imported file's stem (`package:x/y.dart` → `y`); `extends`/`with`/`implements` → `extends`.
- **Ruling clause:** if the grammar cannot yield these for the samples, write `Ruling: <what> — <why> — <cost>` in the ledger and implement a conservative line-oriented fallback with the same `FileIndex` contract (class/function declaration regexes with bounded quantifiers, brace-depth tracking for `end_line`); the same tests apply.
- [ ] **Step 1: Explore and write failing tests** (all rules above, plus a syntax-error sample that returns without raising and a deeply nested parenthesis sample without `RecursionError`).
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** new tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: dart extractor`.

---

### Task 6: Dispatch and in-memory index

**Files:**
- Create: `app/review/index/extract.py`, `app/review/index/build.py`
- Modify: `app/config.py`
- Test: `tests/review/index/test_build.py`

**Interfaces:**
- Consumes: Tasks 1-5; `SnapshotStore.get(snapshot_id, path) -> bytes`; `SnapshotFile` rows.
- Produces:
  - `extract_file(path: str, data: bytes) -> FileIndex | None` — None for unsupported extension or NUL byte in the first 8 KB (binary); sets `parse_error` from `parse(...)`.
  - `is_test_path(path: str) -> bool` — true when any directory segment is `tests`, `test`, `__tests__`, `spec`, `specs`, or the file name matches `test_*.py`, `*_test.py`, `*.test.(js|jsx|ts|tsx)`, `*.spec.(js|jsx|ts|tsx)`, `*Test.php`, `*_test.dart` (case-insensitive on the directory part only).
  - `CodeIndex` with fields `files: dict[str, FileIndex]`, `stats: IndexStats(files_indexed: int, files_skipped_size: int, files_skipped_limit: int, files_unreadable: int, parse_errors: int)`, and methods `symbols_named(name: str) -> list[Symbol]`, `references_to(name: str) -> list[Reference]` (non-import references only), `test_references_to(name: str) -> list[Reference]`.
  - `build_index(read: Callable[[str], bytes], files: Iterable[tuple[str, int, bool]], settings: Settings) -> CodeIndex` — `files` yields `(path, size_bytes, is_binary)`; `read(path)` returns content.
- Config (`app/config.py`): `max_index_files: int = 20_000`, `max_index_file_bytes: int = 1_000_000`, `max_base_files: int = 100`, `risk_high_callers: int = 10`, `risk_medium_callers: int = 3`.

- [ ] **Step 1: Write failing tests**: unsupported and binary files are ignored (not counted as skipped); a supported file over `max_index_file_bytes` is not read and counts in `files_skipped_size`; with `max_index_files=2` and four supported files, only two are indexed (sorted path order) and `files_skipped_limit == 2`; a file whose `read` raises `OSError` is skipped and counted in `files_unreadable`; parse-error files are indexed and counted in `parse_errors`; `symbols_named`/`references_to` return entries across files; `test_references_to` returns only references from `is_test_path` files; `is_test_path` table-driven for each pattern above and false for `src/latest.py`, `contest/app.py`.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement**; lookups use dicts built once at the end of `build_index`.
- [ ] **Step 4: Run** new tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: in-memory code index`.

---

### Task 7: Fetch a file at a commit

**Files:**
- Modify: `app/review/github_api.py`
- Test: `tests/review/test_github_api.py` (extend, using the existing fake-transport style in that file)

**Interfaces:**
- Produces: `GitHubApi.get_file(self, repo: str, path: str, ref: str, max_bytes: int) -> bytes | None` — `GET /repos/{repo}/contents/{quoted path}?ref={ref}`. Returns None on 404 (`GitHubNotFound`), when the response is not a single file object (directory/symlink/submodule list), when `size` exceeds `max_bytes`, when `encoding != "base64"` (GitHub omits content for files over 1 MB), or when decoding fails. Other `IngestError` subclasses propagate unchanged.
- Validation: `_check_repo(repo)`; `ref` must match `^[0-9a-f]{40}$` else `ValueError`; `path` non-empty, no NUL, no `..` segment, ≤1024 chars else `ValueError`; path segments are percent-encoded with `urllib.parse.quote(path, safe="/")`.

- [ ] **Step 1: Write failing tests**: success decodes base64 (with embedded newlines, as GitHub sends); the request URL has the quoted path and `ref` query; 404 returns None; list response returns None; `size` above `max_bytes` returns None; non-base64 `encoding` returns None; 403 rate limit raises `GitHubRateLimited` (existing mapping); bad ref/path raise `ValueError` without making a request; the token never appears in any raised message.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** reusing `_get`. **Step 4: Run** tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: github contents fetch for base files`.

---

### Task 8: Changed symbols

**Files:**
- Create: `app/review/index/changes.py`
- Test: `tests/review/index/test_changes.py`

**Interfaces:**
- Consumes: `FileIndex`, `Symbol`.
- Produces:
  - `FileChange(path: str, previous_path: str | None, status: str, changed_ranges: list[list[int]])` — dataclass; `status` is the GitHub file status (`added|removed|modified|renamed|changed|copied|unchanged`).
  - `ChangedSymbol(qualname: str, name: str, kind: str, path: str, change: str, is_public: bool, start_line: int, end_line: int)` — `change` in `added|modified|removed|signature_changed`; for `removed`, `path` is the **base** path and lines are base lines.
  - `find_changed_symbols(head: dict[str, FileIndex], base: dict[str, FileIndex | None], changes: list[FileChange]) -> list[ChangedSymbol]` — `base` is keyed by the file's base path (`previous_path or path`); a missing key or None value means base unavailable.

Rules (one test each):
- `added` file: every head symbol → `added`. `removed` file: every base symbol → `removed` (needs base; if unavailable, nothing can be said — no entries).
- Otherwise, for each head file (key `path`) with a head `FileIndex`: if base available for `previous_path or path`, compare by `qualname`: only in head → `added`; only in base → `removed`; in both → `signature_changed` when `signature` differs, else `modified` when `body_hash` differs, else unchanged (not reported). This catches pure line deletions inside a function, which `changed_ranges` cannot (the Plan 2A range parser yields nothing for deletions).
- If base unavailable: fallback — head symbols whose `[start_line, end_line]` overlaps any changed range → `modified`; removal cannot be detected.
- Renamed file: symbols compared against base under the old path; unchanged symbols are not reported.
- Result order: by `(path, start_line, qualname)`; deterministic.
- [ ] **Step 1: Write failing tests** for all rules above, including: deleting one line in a function body (hashes differ, ranges empty) → `modified`; a function removed from a still-existing file → `removed`; a deleted file whose base is unavailable → `[]`; a head file with no `FileIndex` (unsupported language) is ignored.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: changed symbol detection`.

---

### Task 9: Blast radius

**Files:**
- Create: `app/review/index/blast.py`
- Test: `tests/review/index/test_blast.py`

**Interfaces:**
- Consumes: `CodeIndex` (Task 6), `ChangedSymbol` (Task 8).
- Produces:
  - `Caller(path: str, line: int, caller: str | None, depth: int, is_test: bool)`.
  - `Impact(symbol: ChangedSymbol, callers: list[Caller], caller_count: int, tested: bool, ambiguous: bool)` — `callers` holds at most 50 entries (depth 1 first, then depth 2, sorted by path/line); `caller_count` is the true number of distinct `(path, caller)` pairs at depth ≤ 2 outside tests; `tested` is true when `index.test_references_to(name)` is non-empty, or any depth-1 caller is itself referenced from a test.
  - `COMMON_NAMES: frozenset[str]` — `get set add all find new run main init constructor __init__ __construct __call__ __str__ __repr__ toString build render handle index create update delete save load open close start stop` (module constant).
  - `blast_radius(index: CodeIndex, changed: list[ChangedSymbol]) -> list[Impact]` — one `Impact` per changed symbol with `change != "added"` (added symbols have no prior callers).
- Rules: depth 1 = non-import, non-test references to the symbol's simple `name`, excluding references located inside the changed symbol itself (same path, line within its range); depth 2 = references to the simple name of each depth-1 caller's enclosing symbol (when `caller` is not None). `ambiguous` = the name is in `COMMON_NAMES`, or `index.symbols_named(name)` has more than one entry other than the changed symbol's own definition path. Cycle-safe (visited set on `(path, caller)`).
- [ ] **Step 1: Write failing tests**: depth-1 and depth-2 callers; recursion/self-reference excluded; mutual recursion terminates; callers capped at 50 while `caller_count` stays true (60 callers → 60 and 50 listed); test-file calls make `tested` true and are excluded from `caller_count`; `get` is ambiguous; a name defined in two files is ambiguous; added symbols produce no impact; deterministic ordering.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: blast radius from name-matched references`.

---

### Task 10: Risk rules

**Files:**
- Create: `app/review/index/risk.py`
- Test: `tests/review/index/test_risk.py`

**Interfaces:**
- Consumes: `Impact`, `ChangedSymbol`, `FileChange`, `Settings`, `language_for`.
- Produces: `Risk(level: str, reasons: list[str])`; `assess_risk(impacts: list[Impact], changed: list[ChangedSymbol], changes: list[FileChange], parsed_paths: set[str], settings: Settings) -> Risk`. `level` in `low|medium|high|unknown`. `parsed_paths` = changed paths that were successfully indexed without parse error.

Rules, evaluated in order (each reason is a short human string that names the symbol and the numbers; keep to one line):
1. **HIGH** if any non-ambiguous impact has: a `removed` or `signature_changed` symbol that `is_public` with `caller_count >= 1`; or `caller_count >= settings.risk_high_callers`.
2. else **MEDIUM** if any: an impact with `caller_count >= settings.risk_medium_callers` and not `tested`; any `signature_changed` public symbol (even with no callers); any `removed` symbol (any visibility) with callers; any ambiguous impact with `caller_count >= settings.risk_medium_callers`; a changed file path that looks like a migration (`/migrations/` segment, `alembic/versions/`, `database/migrations/`, or suffix `.sql`).
3. else **UNKNOWN** if code files changed (`language_for(path)` not None for any change) but none of them is in `parsed_paths`.
4. else **LOW**; reasons include `"no code files changed"` when no change has a supported language, else `"no callers found for changed symbols"` / counts as appropriate.
Always include informational reasons for each impact that drove the level, plus `"call graph is name-matched and best-effort"` whenever any impact exists. Never output a "safe" wording.
- [ ] **Step 1: Write failing tests**, one per rule: removed public symbol with 1 caller → high; `get` removed with 20 callers (ambiguous) → medium, not high; 3 untested callers on a modified symbol → medium, same with `tested=True` → low; 10 callers → high; migration path → medium; docs-only PR → low with "no code files changed"; code file changed but its parse failed → unknown; mixed parsed/unparsed code files → not unknown; thresholds read from `Settings(risk_high_callers=2)`; reasons never contain "safe".
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement.** **Step 4: Run** tests then suite, expect PASS.
- [ ] **Step 5: Commit** `feat: rule-based regression risk`.

---

### Task 11: Persist analysis

**Files:**
- Modify: `app/models.py`
- Create: `migrations/versions/0004_revision_analysis.py`, `app/review/analyze.py`
- Test: `tests/test_models_analysis.py`, `tests/review/test_analyze.py`

**Interfaces:**
- Consumes: Tasks 6-10; `PullRequestRevision`, `PullRequestFile`, `SnapshotFile`, `GitHubApi.get_file`.
- Produces:
  - Model `RevisionAnalysis(_Common, Base)`, table `revision_analyses`: `revision_id` UUID FK `pull_request_revisions.id` **unique** (`uq_revision_analyses_revision_id`), indexed; `status` String(16) with CHECK `ck_revision_analyses_status in ('ready','failed')`; `error` Text nullable; `risk_level` String(16) with CHECK `ck_revision_analyses_risk_level in ('low','medium','high','unknown')`; `risk_reasons` JSON list; `changed_symbols` JSON list; `impacts` JSON list; `stats` JSON dict.
  - Migration 0004 (`down_revision = "0003"`): creates the table and replaces `ck_jobs_kind` so jobs may be `'poll_project','ingest_revision','analyze_revision'` (drop then create the constraint; downgrade restores the old one).
  - `analyze_revision(session: Session, store: SnapshotStore, revision: PullRequestRevision, api: GitHubApi, settings: Settings) -> None` — flushes, never commits. Does nothing unless `revision.status == "ready"` and `snapshot_id` is set. Replaces any existing analysis row for the revision. Steps: load file list from `SnapshotFile` → `build_index(lambda p: store.get(snapshot_id, p), ...)`; load `PullRequestFile` rows → `FileChange`s; fetch base files via `api.get_file(repo, base_path, revision.base_sha, settings.max_index_file_bytes)` for changed files with a supported language and status not `added`, at most `settings.max_base_files` (rest counted in `stats["base_files_skipped"]`); a per-file `IngestError` makes that file base-unavailable; `GitHubRateLimited` stops further base fetching (remaining counted as skipped) but does not fail the analysis; base content is parsed with `extract_file`; then `find_changed_symbols` → `blast_radius` → `assess_risk`; JSON-serialise dataclasses (`dataclasses.asdict`); `stats` = index stats plus `base_files_fetched`, `base_files_skipped`, `changed_symbols_total`. Store at most 500 changed symbols and 200 impacts (counts in stats when cut).
- A failure inside analysis (any exception except `GitHubRateLimited`-handled-above) propagates after the savepoint rolls back so the job retries; no partial row is left.

- [ ] **Step 1: Write failing model tests** (unique per revision, both CHECK constraints reject bad values, JSON round-trip). **Step 2: Write failing analysis tests** using the fake-API and `LocalSnapshotStore(tmp_path)` style of `tests/review/test_ingest.py`: a revision whose head removes a function that another file still calls and whose base file is served by the fake → one `removed` symbol, risk `high`, caller path+line in `impacts`; base fetch returning None for a modified file falls back to ranges; `max_base_files=1` with two changed files increments `base_files_skipped`; rate-limited base fetch still yields an analysis; re-running replaces (one row); non-ready revision is a no-op; docs-only revision → `low`; stored text contains no NUL/surrogates; no token anywhere in stored JSON.
- [ ] **Step 3: Run**, expect FAIL. **Step 4: Implement** model, migration, `analyze_revision` (savepoint around the replace-and-insert).
- [ ] **Step 5: Verify migration** against the **test** database only: `DATABASE_URL=<test db url> .venv/Scripts/python -m alembic upgrade head`, then `downgrade 0003`, then `upgrade head` again. Expected: all three succeed.
- [ ] **Step 6: Run** new tests then suite, expect PASS. **Step 7: Commit** `feat: persist revision analysis`.

---

### Task 12: Worker job, API, end-to-end, docs

**Files:**
- Modify: `app/worker.py`, `app/api/pulls.py`, `backend/README.md`
- Test: `tests/review/test_worker.py` (extend), `tests/api/test_analysis_api.py`, `tests/review/test_e2e_analysis.py`

**Interfaces:**
- Consumes: Task 11 `analyze_revision`; `enqueue`.
- Produces:
  - Worker handler `_handle_analyze` registered as `_HANDLERS["analyze_revision"]`: loads the revision from `payload["revision_id"]`, no-op if missing or not ready, otherwise `_with_api(make_api, token, lambda api: analyze_revision(session, store, revision, api, settings))`, returns None (creates no snapshot).
  - `_handle_ingest` enqueues `analyze_revision` (dedupe key `f"analyze:{revision_id}"`, payload `{"revision_id": str(id)}`) when the revision is `ready` after ingestion and was not ready before it ran. A dedupe hit is fine.
  - `GET /revisions/{revision_id}/analysis` → 200 `{revision_id, status, risk_level, risk_reasons, changed_symbols, impacts, stats, created_at}`; 404 `{"detail": "no analysis yet"}` when the revision exists but has no row; 404 `{"detail": "revision not found"}` otherwise. Requires login like the other pull routes.
  - README section "Regression risk (Plan 2B)": what is computed, that it is best-effort and name-matched, the rules and thresholds (`risk_high_callers`, `risk_medium_callers`), size/limit settings, endpoint, and known limits (Dart grammar maturity, no framework awareness such as Laravel routes or WordPress hooks, dynamic dispatch invisible, analysis rerun only when a revision is re-ingested, base fetch capped at `max_base_files`).

- [ ] **Step 1: Write failing tests**: worker test that running an `ingest_revision` job to success leaves one queued `analyze_revision` job, and a second ingest of an already-ready revision does not enqueue another; worker test that `analyze_revision` job creates the analysis row via the fake API; API tests for 200, both 404 messages, and 401 without login; e2e test (fake GitHub API and fetcher as in `test_e2e_pr_intake.py`) from `poll_project` through `ingest_revision` to `analyze_revision` ending with a stored high-risk analysis for a PR that deletes a called function.
- [ ] **Step 2: Run**, expect FAIL. **Step 3: Implement** the handler, enqueue, route and README. `_record_failure` needs no new branch (a failed analysis job just fails; there is no revision state to update).
- [ ] **Step 4: Run** `.venv/Scripts/python -W error -m pytest -q tests`. Expected: all pass, no warnings.
- [ ] **Step 5: Commit** `feat: analysis job, endpoint and docs`.

---

## Self-Review notes

- **Spec coverage:** index (Tasks 1-6), changed-symbol detection incl. removed/renamed via base (7-8), call graph depth and test-reference heuristic (9), fixed-rule risk with migrations and public signatures (10), storage/API (11-12). §8b "thresholds configurable" → Settings (Task 6). Out of scope here: framework-aware depth, AI explanation (2D), deterministic tools (2C), comments (Plan 3).
- **Type consistency:** `FileChange`/`ChangedSymbol` (Task 8) are consumed unchanged by Tasks 9-11; `Impact` (Task 9) by Task 10-11; `Settings` fields defined once in Task 6.
- **Rulings made (mine, flag if wrong):** index kept in memory and only results stored (no symbol tables; Plan 4 can add them); name-based matching with an explicit `ambiguous` flag instead of import resolution; ambiguous names can raise at most MEDIUM; base files fetched via the contents API for changed files only, capped at 100; deletions inside a function are caught by comparing symbol body hashes, not line ranges; Dart extractor may fall back to a regex extractor if the grammar is unusable.
- **Known limits carried:** each analysis re-parses the whole head snapshot (cost grows with repo size, capped by `max_index_files`); analysis is not recomputed for a revision unless it is re-ingested.
