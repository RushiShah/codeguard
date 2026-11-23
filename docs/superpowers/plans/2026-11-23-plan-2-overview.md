# Plan 2 Overview — PR Review Pipeline (split into 2A–2D)

Spec: `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§8 architecture, §8b/8c calls, §9 phase 2).
Builds on Plan 1 (merged to `master`, f92a669): ingestion, snapshots, stack detection, API.

Plan 2 delivers the user's main pain: "after I approve a PR, did it break anything?" plus
standards-aware feedback. It is too large for one reviewable plan, so it ships as four plans,
each producing working, testable software on its own:

| Plan | Delivers | Depends on |
|---|---|---|
| **2A — PR intake** (written) | Opt-in per project; background worker polls GitHub for open PRs; each new head commit becomes a *revision* with a full head snapshot, changed-file list, patches and changed line ranges; API to list/inspect PRs | Plan 1 |
| **2B — Code index and blast radius** | Tree-sitter symbol + call/import graph for PHP, JS/TS, Python, Dart; changed-symbol detection (including removed/renamed symbols via base file fetch); rule-based regression-risk evidence ("N callers, M untested") | 2A |
| **2C — Deterministic tools** | Semgrep, Gitleaks, linters run in resource-limited containers on the head snapshot; findings normalised to the spec's finding model | 2A (parallel with 2B) |
| **2D — AI review and verdict** | Provider-agnostic LLM stage (Claude default) that triages tool facts + diff + blast radius, drafts the change-request text, produces the verdict; findings/verdict stored and exposed by API; privacy_mode enforced here | 2B, 2C |

Plan 3 (standards, GitHub comments, dashboard UI) and Plan 4 (whole-codebase scan) follow.

## Decisions made for Plan 2 (mine, not owner-decided — flag if wrong)

- **Work queue = a Postgres table with `FOR UPDATE SKIP LOCKED`, not Celery/Redis.** One user, one worker
  process; avoids a second moving part (Redis port 6379 already collides on the owner's machine).
  Redis stays provisioned for later. Revisit only if throughput demands it.
- **Polling, not webhooks** (spec §8c). Conditional requests (ETag) keep it cheap on rate limits.
- **Opt-in per project** (`review_enabled`, default false): nothing is polled, stored or (later) sent to an
  AI until the owner enables it for that project.
- **Revision = one PR head commit.** A force-push or new commit creates a new revision; old ones are kept
  for history. Draft PRs are tracked but not ingested until marked ready.
- **Head snapshot is the full repo at the head commit** via the existing Plan 1 GitHub fetcher + builder
  (gives the surrounding context blast-radius needs). Base-side files are fetched on demand in 2B.
- **Patches and PR titles/bodies are untrusted data** (prompt-injection surface): stored as text, size-capped,
  never executed or interpolated into anything but quoted data blocks in later AI prompts.
- **Assumption to verify manually once a token exists:** a tarball request by head commit SHA against the
  *base* repo works for fork PRs (GitHub keeps PR head commits reachable in the base repo); fallback is
  the `refs/pull/<n>/head` ref. Both are accepted by the existing ref validation.
