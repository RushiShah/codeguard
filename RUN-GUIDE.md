# AI CodeGuard — How to run it and what you need to provide

Everything runs on your own Windows machine. Nothing is sent anywhere unless you
turn it on (AI key, GitHub token, GitHub posting).

## 1. One-time prerequisites

| Need | Why | Check |
|---|---|---|
| Docker Desktop (running) | Runs Postgres and the sandboxed scanners | `docker ps` works |
| Python venv at `backend/.venv` | Runs the backend | see `backend/README.md` (setup) |
| Node.js + npm | Runs the dashboard | `node -v` |

Pull the scanner images once (otherwise scans/reviews report "tool not run"):

```
docker pull semgrep/semgrep:1.99.0
docker pull zricethezav/gitleaks:v8.21.2
docker pull ghcr.io/astral-sh/ruff:0.8.4
```

Install dashboard packages once:

```
cd D:\codeguard\frontend
npm install
```

## 2. Start the backend

```
powershell -ExecutionPolicy Bypass -File D:\codeguard\start.ps1
```

It starts Postgres, applies database migrations, starts the review worker (only
if `GITHUB_TOKEN` is set, see below) and serves the API on http://127.0.0.1:8000.
Leave this window open; Ctrl+C stops it.

**First run only:** it asks you to choose an admin password and creates
`backend/.env` with a random JWT secret and your password hash. This password is
what you use to sign in to the dashboard.

## 3. Start the dashboard (second window)

```
cd D:\codeguard\frontend
npm run dev
```

Open http://localhost:3000 and sign in with your admin password.
(Optional production-style run: `npm run build` then `npm start`, same address.)

## 4. What you need to provide (edit `backend/.env`, then restart start.ps1)

| What | Setting in `backend/.env` | Needed for |
|---|---|---|
| Admin password | asked on first run | Logging in (required) |
| GitHub token (read access to your repos) | `GITHUB_TOKEN=...` | GitHub projects, PR polling, GitHub snapshots. **The worker does not start without it, so ZIP scans also need it set** |
| Anthropic API key | `ANTHROPIC_API_KEY=...` (provider defaults to `anthropic`, model `claude-opus-5-5`; change with `AI_PROVIDER` / `AI_MODEL`) | AI review and the AI part of scans. Without it you still get the tool findings |
| Permission to post to GitHub | `GITHUB_WRITE_ENABLED=true` and a token with "Pull requests: Read and write" (classic `repo` token if a fine-grained one cannot reach the repo) | Posting reviews to PRs. Off by default; nothing is ever written to GitHub until you turn it on and confirm each post |

Never paste the contents of `backend/.env` into chat or commit it; it is git-ignored.

## 5. First use

**Scan a codebase from a ZIP (no GitHub needed apart from the worker token):**
1. Projects → create a project (source: ZIP).
2. Upload your ZIP (up to 200 MB).
3. Click **Scan this snapshot**.
4. Open **Scans**; the report fills in when the scan finishes (page refreshes itself).
   You see top findings, all findings with filters, and **gaps** (what was NOT checked).
5. Download the Markdown export from the report page.

**Review a developer's PR (GitHub):**
1. Projects → add `owner/repo`, set privacy mode, enable review.
2. Wait for the poll (every 2 min) or click poll now; open the PR → run review.
3. Read the findings and the recommendation, edit the draft comments, preview.
4. Confirm posting (only works if `GITHUB_WRITE_ENABLED=true`).

## 6. Privacy modes (per project)

- `full_ai`: relevant code may be sent to the AI provider.
- `tools_only`: the AI is never called and no files are read for it; you get scanner results only.
- Even in `full_ai`, a scan skips the AI step unless the secret scanner (gitleaks) completed in full, so secrets are not sent out.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| Dashboard login says unavailable / 503 | `backend/.env` has no login yet: run `start.ps1` once |
| "docker compose failed" | Start Docker Desktop, wait until it is ready, rerun |
| Scans stay "queued" | Worker not running: set `GITHUB_TOKEN` in `backend/.env`, restart `start.ps1` (see `backend/worker.log`) |
| Report shows "tool not run" gaps | Pull the scanner images (section 1) |
| AI skipped (`ai_not_run`) | No `ANTHROPIC_API_KEY`, `tools_only` mode, or secret scan incomplete |
| Browser says Host not allowed (421/400) | Use `localhost` or `127.0.0.1`; other hosts are blocked on purpose |
| Postgres not up after reboot | `docker start codeguard-postgres-1` or rerun `start.ps1` |

## 8. Running the tests (optional)

```
cd D:\codeguard\backend ; .venv\Scripts\python -W error -m pytest -q tests
cd D:\codeguard\frontend ; npm test ; npx tsc --noEmit ; npm run build
```

Tests use separate `_test` databases and make no real network or AI calls.
