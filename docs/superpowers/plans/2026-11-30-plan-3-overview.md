# Plan 3 Overview — Delivery, Standards, Dashboard (split into 3A–3C)

Spec: `docs/superpowers/specs/2026-11-23-ai-codeguard-design.md` (§7 decisions, §8b output format, §9 phase 3 "Standards system + GitHub comment posting", §8 "UI (minimal)").
Builds on Plans 1–2D (merged to `master`): ingestion, PR intake, risk analysis, tool findings, AI review with a rule-computed recommendation.

Phase 3 in the spec is too large for one reviewable plan. It ships as three plans, each producing working, testable software:

| Plan | Delivers | Depends on |
|---|---|---|
| **3A — GitHub comment delivery** (written) | Owner-controlled posting of a review to the PR: editable draft change request, exact preview with a content hash, one updatable summary comment, de-duplicated inline comments, nothing posted without the owner's explicit approval | 2D |
| **3B — Standards** | Starter rule packs per ecosystem, per-project and organisation rule sets with severity, "draft rules from this codebase" suggestions the owner accepts/rejects, executable rules (Semgrep config) vs guidance rules (judged by the AI), standards fed into the review; legacy violations flagged only in scans | 2C, 2D |
| **3C — Dashboard UI** | Next.js minimal UI: login, projects, PR list and review page (findings, recommendation, edit draft, preview and approve posting), standards editor, settings | 3A, 3B |

## Decisions made for Plan 3 (mine, not owner-decided — flag if wrong)

- **Order 3A → 3B → 3C.** 3A is the owner's stated pain ("send the developer a precise change request") and needs no UI: it ships as API endpoints that the dashboard (3C) will drive. The frontend still comes last, as the owner asked.
- **Nothing is ever posted automatically.** Posting needs (1) `GITHUB_WRITE_ENABLED=true` in the environment, (2) an explicit approve call carrying the hash of the exact preview the owner saw. The spec's "no automatic posting by default" stays the default and the only mode in 3A.
- **Reviews are posted as `COMMENT` only** — never `APPROVE` or `REQUEST_CHANGES` events. The tool gives evidence; the owner approves PRs on GitHub himself.
- **One summary comment per PR, updated in place** on every posted revision; inline comments are only added, never edited or duplicated.
- **Identity:** comments appear as the owner's GitHub account (the personal access token's owner). A GitHub App identity is a later option.
