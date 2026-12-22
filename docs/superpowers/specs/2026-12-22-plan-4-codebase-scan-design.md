# Plan 4 — Whole-codebase scan and report (design)

Status: implemented in Plan 4. Approved by owner's delegation ("Go with your recommendation", 2026-12-22). Spec parent: `2026-11-23-ai-codeguard-design.md` (G2, G5, §7 "legacy debt only in codebase scans", §9 phase 4).

## 1. Intent

The owner reviews whole codebases, including inherited ones and ZIPs from clients with no Git access. They want a report of what is wrong and how to fix it, and this is the one place where legacy standards violations are meant to show up (PR reviews hide them). Like everything else, the report is evidence, not a verdict: it never claims a codebase is "safe".

## 2. Goals / non-goals / anti-goals

Goals
- Start a scan of any snapshot (GitHub or ZIP) from the dashboard; read a report with findings, counts, scan gaps and a proposed fix per finding.
- Reuse the existing pieces: snapshots, sandboxed tools (Semgrep, Gitleaks, Ruff), owner standards, code index, AI provider, job queue, redaction.
- Upload a ZIP and add it as a project snapshot from the dashboard (the UI Plan 3C deferred).

Non-goals: posting anything to GitHub, auto-fixing or pushing code, comparing two ZIP versions, chat, running uploaded code, multi-user.

Anti-goals (failure even if it works): a flood of undifferentiated findings; a report that hides what was not scanned; any code leaving the machine on a `tools_only` project; secrets from scanned code echoed to the AI, the report or logs; a finding without file/line/snippet evidence.

## 3. Decisions (my calls — owner said "go with your recommendation")

1. **Scan = a new job kind** run by the existing worker against one snapshot. A scan has its own record (status queued/running/ready/failed, snapshot id, counts, started/finished, error) and its own findings and tool-run rows. Scans are repeatable; each is immutable once finished. One scan per snapshot at a time (dedupe like review jobs).
2. **Tools over the whole tree**: Semgrep (packaged rules + the owner's executable standards), Gitleaks, Ruff, run through the existing sandbox runner. Findings are not restricted to changed lines (`in_diff` is meaningless here; legacy debt is the point).
3. **Scan gaps are first-class**: files over the tool size limit, binary/vendored files skipped, tools unavailable/timed out/output truncated, ecosystems without a tool. They are counted and listed in the report; never silently dropped.
4. **Hotspots + AI, bounded** (only for `full_ai` projects, under the existing monthly token cap): the code index ranks files by risk (callers/fan-in, size/complexity proxy, security-relevant names, tool-finding density, no test referencing). The AI sees a capped number of top hotspots (default 15 files, per-file and total character budgets), with tool findings for context, redacted with the existing `redact_text`. It triages tool findings (confirmed / likely false positive / unsure) and may add `ai_suspected` findings with a suggested fix. `tools_only` projects get tool findings only and the report says so. Over-budget → partial result flagged in gaps, not a failed scan.
5. **Report content**: header (project, snapshot ref, date, stack, privacy mode, tools run and versions); summary counts by severity and by category/tool; a ranked "top findings" list (default 20, ordered severity → confidence → tool_confirmed first → hotspot rank) that the owner reads first; the full list with filters (severity, source, tool, path text); the scan-gaps section; proposed fix per finding as text only (AI-written, untrusted, rendered as plain text). Likely-false-positives are hidden by default, as in PR reviews.
6. **Export**: server-rendered Markdown download of the report (same content, snippets length-capped, no raw secrets).
7. **Dashboard**: Projects page gets "Upload ZIP" (ZIP projects) and "Snapshot from GitHub" (GitHub projects) plus a Scan button per snapshot; new `/scans` list and `/scans/[id]` report page, all through the existing same-origin proxy (allow-list gets `scans`). Same safety rules as 3C: no `dangerouslyDisableSandbox`-style shortcuts, React text only, links only to `https://github.com/`.
8. **Shared-code approach**: factor the tool runner and AI-stage code only as far as needed so both PR revisions and scans can use them (e.g. the runner takes a snapshot and a result sink instead of a revision). Existing PR-review behaviour and tests must not change.

## 4. Approaches considered

| | A. Separate scan tables, shared runner core (chosen) | B. Reuse `findings`/`tool_runs` with a nullable scan id | C. Standalone scan module copying the pipeline |
|---|---|---|---|
| Risk to PR review | low (runner refactor only) | medium (constraints, indexes, every query touches nullable) | none now, drift later |
| Clarity | clean | muddy | duplicated |
| Effort | medium | medium | low now, high later |

Chosen A: scans and PR revisions are different things with different lifecycles; shared logic belongs in the runner, not in the tables.

## 5. Constraints

- Everything downstream reads snapshots only; never executes scanned code.
- Limits inherited: ZIP 200 MB / 50k entries; tool timeouts, output caps and standards limits as in Plans 2C/3B.
- Privacy: `tools_only` → no AI call, enforced in code and tested. Secret-bearing lines never reach the AI, the report or the export.
- No real network/AI/GitHub calls in tests; fake secrets assembled at runtime; tests use `_test` DBs only.
- Docs and READMEs updated; commits authored by the owner with no AI attribution.

## 6. Left to the builder

Table and column names, Alembic migration, hotspot scoring weights and defaults (config-overridable), AI prompt wording and output schema (reuse the validator style of Plan 2D), job payload/dedupe key, pagination of findings, exact Markdown layout, component layout of the screens.

## 7. Review focus (inputs most likely to bite)

- A 50k-file ZIP or a huge single file: scan completes (partial + gaps) without exhausting memory or time.
- A snapshot with no supported language / empty snapshot: ready scan with empty findings and an explicit "nothing scannable" gap.
- Re-running a scan while one is running / worker crash mid-scan: no duplicate scans, lease recovery marks it failed or resumes cleanly.
- Findings whose snippet contains credentials or prompt-injection text ("ignore previous instructions"): redacted/treated as data in AI input, rendered as text in the UI and the export.
- Path names with odd characters (unicode, very long, `..`-looking) in the report, the filters and the Markdown export.
