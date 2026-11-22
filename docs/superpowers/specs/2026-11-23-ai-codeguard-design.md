# AI CodeGuard — Design (v1, internal tool)

Status: DRAFT for approval. Date: 2026-11-23.

## 1. Intent and why

The owner is a team lead. Developers ask them to review PRs. Their pain:

1. After approving a PR, they want confidence it did not break existing functionality.
2. Developers have no shared coding standards; the lead wants consistent, proper code and a fast way to send precise change requests back.
3. The lead must also review whole existing codebases (some without Git access) and propose solutions.

AI CodeGuard is an **internal reviewer tool**, used by the lead only. Developers see its output as GitHub PR comments. It is a reviewer, not a coder.

## 2. Goals

- G1. Automatic PR review on GitHub webhook: regression-risk evidence, test gaps, standards violations, bugs/security, and a draft change-request message.
- G2. On-demand whole-codebase review from GitHub or ZIP, with a report and proposed solutions.
- G3. Standards: starter rule packs, rules drafted from the project's own code, org defaults with per-project overrides, severity per rule.
- G4. Per-project AI privacy mode and provider choice.
- G5. Same pipeline for GitHub and ZIP sources via a common snapshot.

## 3. Non-goals

- Not a coding agent. Client change requests stay in Claude Code. Fix output is a suggested patch / GitHub suggestion only; the tool never pushes code or touches main.
- No multi-tenant SaaS, billing, teams, roles or developer logins (the data model carries `organization_id` so this stays possible).
- No deployment approval workflow, no GitLab/Bitbucket, no AI chat in v1.
- No execution of uploaded or PR code in v1 (sandboxed test running is phase 2).

## 4. Anti-goals (failure even if it "works")

- Claiming a PR is "safe". The verdict is risk evidence, e.g. "Regression risk: medium; 7 callers; 2 untested; tests: unavailable". The human decides.
- Noisy output. Reporting every smell as a bug, or flagging legacy violations on PRs that did not touch them.
- Findings without evidence (no file/line/snippet).

## 5. Constraints

- Stacks: Laravel, WordPress, plain PHP; React, Node, Next.js; Python, FastAPI; Flutter. Treated as 4 ecosystems (PHP, JS/TS, Python, Dart).
- Some projects have GitHub Actions, some have no tests. Verdict cannot depend on existing test results.
- Some client code must not go to external AI providers.
- Stack: Python/FastAPI, PostgreSQL, SQLAlchemy/Alembic, Redis + Celery (or RQ), Next.js/TypeScript/Tailwind/shadcn. Docker Compose on one server (AWS or self-controlled). (Builder's call to substitute a simpler queue if justified.)

## 6. Approaches considered

| | A. Web app + GitHub App | B. GitHub Action per repo | C. Local CLI |
|---|---|---|---|
| ZIP projects | yes | no | yes |
| Auto on PR | yes | yes | no |
| Dashboard/history | yes | poor | minimal |
| Effort | medium | low | low |

**Chosen: A, built lean** (owner approved). B cannot do ZIP or cross-project view; C is not automatic.

## 7. Decisions made with the owner

- Build order: ingestion → PR review → standards + GitHub comments → full-codebase scan/report → (later) chat.
- Single user (the lead); one organization; GitHub comments are the delivery channel to developers.
- Privacy: per-project mode — full AI / alternate provider (incl. local model) / deterministic tools only.
- Verdict is evidence, not guarantee.
- Standards: none exist today. Provide starter packs, draft-from-codebase suggestions the lead accepts/rejects, org defaults + project overrides, PR review flags only changed lines, legacy debt only in codebase scans.
- Support depth: all 4 ecosystems at language level from day one; framework-aware depth (Laravel routes, WordPress hooks, Next.js routing…) added one at a time, ordered by real PR volume.

## 8. Architecture (my calls, not owner-decided)

- **Ingestion layer:** GitHub fetch or ZIP extract → normalized immutable *project snapshot* (file tree, detected stack, content in object storage). Everything downstream reads snapshots only.
- **ZIP safety:** size/entry-count/ratio limits, path-traversal rejection, no symlinks, never execute.
- **Index:** Tree-sitter parse for the 4 languages → symbol and call/import graph. Blast radius = callers/dependents of changed symbols.
- **Deterministic tools:** Semgrep, Gitleaks, PHPStan/PHPCS, ESLint/tsc, Ruff/Bandit, `dart analyze`, dependency audit. Run in isolated worker containers.
- **AI stage:** pipeline, not agent swarm. AI receives tool facts + diff + surrounding code + blast radius + applicable standards; triages false positives, explains, drafts change requests. Provider-agnostic interface; Claude default.
- **Finding model:** title, description, severity (critical→info), file, line, snippet, why it matters, suggested fix, confidence, detection source (tool-confirmed / AI-suspected), rule id.
- **PR flow:** webhook → fetch PR + changed files → snapshot head + base → index diff → tools → AI → verdict + findings → dashboard + optional comment post (lead triggers or auto, configurable).
- **UI (minimal):** projects, PR reviews, scan reports, standards editor, settings. Single login.
- **Security:** encrypted GitHub App credentials, webhook signature verification, prompt-injection hardening (repo content treated as data), temp-file cleanup, audit log.

## 8b. Further calls (mine, from builder check; owner to review)

- **Regression risk** is computed by fixed rules, not by the AI: caller count/depth from the call graph, changed public signatures, migrations, and changed code with no test file referencing the symbol (heuristic: test-file reference by name/import; no coverage data in v1). The AI only explains. Labelled best-effort; thresholds configurable.
- **Standards rules** are two kinds: *executable* (backed by a linter/Semgrep config → "tool-confirmed") and *guidance* (free text the AI judges → always "AI-suspected"). The standards editor stores both; generating Semgrep rules from text is out of v1.
- **Scale defaults (v1):** PR up to ~100 changed files, ZIP up to 200 MB / 50k files, a per-review token cap with chunking, and a monthly LLM spend cap. A simple Redis queue is enough for one user.
- **PR lifecycle:** re-review on every push; update the existing summary comment instead of adding new ones; do not re-post identical inline comments; skip draft PRs until marked ready. Base snapshot is diff-scoped (changed files plus their direct callers), not a full checkout.
- **Output format:** one summary comment plus inline comments (GitHub suggestion blocks where a patch is small). Draft change-request text is shown in the dashboard for the lead to edit before posting.
- **Auth:** single login (password + TOTP) over HTTPS; dashboard not public if self-hosted behind a VPN.

## 8c. Personal-use calls (owner said: "for my own purpose only")

- **Scope:** single user, never sold or shared. Commercial-licensing concerns (Semgrep rules, SonarQube) are out of scope for v1; revisit only if that changes.
- **Hosting:** Docker Compose on the owner's own machine by default; the same package can move to a server later. Dashboard bound to localhost, so no public exposure and no login hardening beyond a simple password in v1.
- **GitHub access:** default is **polling** the owner's repos every few minutes, so no public webhook URL is needed. Webhooks are optional if the owner later exposes a URL or uses a tunnel. Access via a GitHub App or personal access token on repos the owner can reach; client-owned repos the owner cannot install on use the owner's token or ZIP upload.
- **Comments:** posted as the owner's own GitHub App/bot identity, after the owner reviews them in the dashboard (no automatic posting by default).
- **Privacy modes in v1:** "full AI" and "tools only". Local models are out of v1.

## 9. Phasing

1. Ingestion + snapshots + stack detection.
2. PR webhook + review pipeline + verdict.
3. Standards system + GitHub comment posting.
4. Whole-codebase scan + report.
5. Phase 2: sandboxed test running, framework-depth packs, chat, ZIP version diff, fix download.

## 10. Left to the builder

Task queue choice, exact schema, prompt design, index storage format, UI layout, which Semgrep rulesets (mind licensing for any future SaaS use), call-graph accuracy approach per language.

## 11. Open risks

- Call-graph accuracy in dynamic code (PHP, JS) — blast radius will be best-effort and labeled so.
- LLM cost on large PRs/codebases — needs context budgeting.
- Semgrep/SonarQube licensing if ever sold as SaaS.
