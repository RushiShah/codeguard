# AI CodeGuard

A personal, self-hosted AI code-review platform for a team lead. It helps you
check that a developer's pull request does not break existing behaviour, enforce
your coding standards, and send precise change requests. It can also scan a whole
codebase (including a ZIP upload) and produce a report.

Runs entirely on your own machine. Nothing leaves it unless you configure an AI
key or GitHub token, and nothing is written to GitHub unless you explicitly turn
that on and confirm each post.

## What it does

- **Ingestion:** import code as an immutable snapshot from a ZIP upload (up to 200 MB) or a GitHub repository, with stack detection.
- **PR review:** polls GitHub for pull requests, indexes the code, scores risk, runs sandboxed scanners and an AI review, and gives a rule-computed recommendation.
- **Sandboxed tools:** Semgrep, Gitleaks and Ruff run in Docker containers.
- **Standards:** your own coding rules are applied to reviews.
- **Posting (opt-in):** edit the draft, preview it, then confirm before it is posted to the PR. Off by default (`GITHUB_WRITE_ENABLED`).
- **Whole-codebase scan:** tool findings across the full tree, ranked hotspots, one bounded AI pass, explicit "gaps" showing what was not checked, and a Markdown export.
- **Dashboard:** Next.js UI for projects, snapshots, PRs, reviews, standards and scans.
- **Privacy per project:** `full_ai` or `tools_only` (the AI is never called). The AI step is also skipped unless the secret scan completed fully.

## Stack

Python, FastAPI, PostgreSQL, SQLAlchemy, Alembic (backend) · Next.js (dashboard) · Docker (database and scanners) · provider-agnostic AI (Anthropic by default).

## Quick start (Windows)

1. Start Docker Desktop.
2. Run the backend: `powershell -ExecutionPolicy Bypass -File start.ps1` (first run asks for an admin password).
3. Run the dashboard: `cd frontend && npm install && npm run dev`, then open http://localhost:3000.

Full instructions, what you need to provide (GitHub token, AI key) and troubleshooting are in **[RUN-GUIDE.md](RUN-GUIDE.md)**.

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | FastAPI app, worker, migrations, tests ([backend/README.md](backend/README.md)) |
| `frontend/` | Next.js dashboard ([frontend/README.md](frontend/README.md)) |
| `docker/`, `docker-compose.yml` | Postgres and scanner setup |
| `docs/superpowers/` | Design specs and implementation plans for each phase |
| `start.ps1` | One-command backend start |
| `RUN-GUIDE.md` | How to run it and what you need to provide |

## Testing

```
cd backend  && .venv/Scripts/python -W error -m pytest -q tests
cd frontend && npm test && npx tsc --noEmit && npm run build
```

Tests use separate `_test` databases and make no real network, AI or GitHub calls.

## Security notes

- Secrets live in `backend/.env` (git-ignored). Never commit it.
- The API only answers on local hosts by default (`ALLOWED_HOSTS`).
- Intended for single-user, local use.

## Status

Phases 1–4 are implemented: ingestion, PR review, standards, dashboard and whole-codebase scan. Not yet proven live: a real AI call and a real GitHub post. Planned later: sandboxed test running, framework-specific rule packs, chat, ZIP version diff.
