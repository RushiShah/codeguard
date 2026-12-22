# CodeGuard dashboard

A local Next.js 15 web UI for the CodeGuard backend: review inbox, PR review with a
guarded posting workflow, projects, and coding standards. It is built for one person on
one machine (localhost only).

## Run

1. Start the backend first, on `127.0.0.1:8000` (see `../backend/README.md`).
2. Then:

```
cd frontend
npm install
npm run dev
```

3. Open <http://localhost:3000> and sign in with the backend's dashboard password.

`npm run build` then `npm start` serves a production build on the same address.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `BACKEND_URL` | `http://127.0.0.1:8000` | Backend base URL. Server-side only; the browser never sees it. |
| `DASHBOARD_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` | Comma-separated host names (no ports) the dashboard answers to. |

## Security model

- **httpOnly session cookie.** Login goes through `/api/auth/login`; the backend JWT is
  stored in an `httpOnly`, `SameSite=Strict` cookie and is never returned to page
  JavaScript.
- **Proxy allow-list.** The browser only talks to `/api/backend/*`, which forwards to
  the backend with `Authorization: Bearer <cookie token>`. Only these first path
  segments are forwarded: `projects`, `pulls`, `revisions`, `standards`, `snapshots`,
  `scans`, `inbox`, and `auth/me`. Path segments are validated strictly (no `..`, encoded
  dots, slashes or odd characters), and only a few request headers are forwarded (`content-type`, `accept`, and, on
  requests with a body, a digits-only `content-length`; never `transfer-encoding`).
- **CSRF.** Every state-changing request needs the `x-cg-csrf: 1` header, and an
  `Origin` header, if present, must match the dashboard's own origin.
- **Host allow-list.** Middleware rejects any request whose `Host` is not allow-listed
  (HTTP 421), which blocks DNS rebinding.
- **Cookie flags and lifetime.** The cookie is `Secure` only over https. Its lifetime
  follows the JWT `exp`, bounded to 1 s..7 days (otherwise 8 h).
- **Logout is client-side only.** It clears the cookie, but the backend has no
  revocation list, so the JWT stays valid until it expires (12 hours).
- **No login rate limit yet.** Set a strong password. Do not expose this to a network:
  localhost only.

## Screens

- **Login** (`/login`): password sign-in.
- **Inbox** (`/`): pull requests across all projects that need attention.
- **Review** (`/pulls/<id>`): the PR's revisions, findings, verdict and draft review;
  edit the draft, preview exactly what would be posted, and post it to GitHub.
- **Projects** (`/projects`): list projects, add one, and toggle review on or off, poll
  now, and add a GitHub project. Privacy mode is shown read-only. Each project has a
  snapshot panel: upload a ZIP (ZIP projects) or snapshot from GitHub (GitHub projects),
  and press **Scan this snapshot** to queue a whole-codebase scan.
- **Scans** (`/scans`): newest scans across all projects with status, project, snapshot
  and severity counts.
- **Scan report** (`/scans/<id>`): status and AI status, **gaps** (what the scan did not
  cover: shown first-class, a clean report with gaps is not a clean bill of health), tool
  runs, hotspots, the AI summary, the top findings, and a filterable findings list
  (severity, source, tool, path substring, "include likely false positives", paged by 50).
  **Download Markdown** saves `scan-<id>.md`.
- **Standards** (`/standards`): packs and rules, enable/disable, and suggested rules
  generated from your code.

## Codebase scans

A scan reviews a whole snapshot, not a pull request. Press **Scan this snapshot** on
`/projects`; the backend worker (which needs `GITHUB_TOKEN` set and must be running, see
`../backend/README.md`) runs gitleaks, semgrep and ruff over the snapshot, ranks hotspots,
and then runs a bounded AI pass over the riskiest files. The page polls until the scan is
`ready` or `failed`.

What a scan does **not** do:

- **Suggestions only.** Fixes are text. CodeGuard never changes your code and never pushes
  or posts anything to GitHub from a scan.
- **`tools_only` projects send no code to an AI provider.** The tools still run and the
  report says the AI pass was skipped (gap `ai_not_run`).
- **It can have gaps.** Large or binary files, tools that did not run or only partly ran,
  findings beyond the per-tool cap, and an AI pass that covered only some files are listed
  under Gaps. Read them before trusting a short findings list.
- AI-written text (summary, AI findings, triage notes) is untrusted and shown as plain text.

**ZIP upload.** Limit 200 MB (enforced by the backend). The proxy gives
`POST /projects/<id>/snapshots/zip` and `.../snapshots/github` a 300 s window; every other
request keeps 15 s (a slow `GET /scans` is a 504 after 15 s). The backend's upload gate
rejects chunked bodies, so the proxy streams the body and forwards the inbound
`content-length` when it is a plain digit string (never `transfer-encoding`).
`next.config.ts` sets `experimental.middlewareClientMaxBodySize: "210mb"`, because Next's
middleware otherwise buffers only 10 MB of a request body. The consequence is that Next
buffers up to 210 MB of any in-flight request body the middleware covers (including
unauthenticated requests) before the Host check runs; that is acceptable for localhost
personal use.

The scan AI pass fails closed: a deployment whose `TOOLS_ENABLED` leaves out gitleaks never
runs the AI review, because the secret scan must complete first.

**Markdown export.** `GET /api/backend/scans/<id>/export.md` returns `text/markdown` with
`nosniff`; the page links to it with the `download` attribute.

**Live upload check.** The in-process smoke test cannot see the 10 MB middleware limit, so a
gated test starts a real `next start` on `127.0.0.1:3101` against a fake backend and sends
a 12 MB multipart upload, comparing length and sha256 at the backend and checking for a
digits-only `content-length` and no `transfer-encoding`:

```
npm run build
LIVE_NEXT=1 npx vitest run tests/live-upload.test.ts      # PowerShell: $env:LIVE_NEXT=1; npx vitest run ...
```

Without `LIVE_NEXT=1` it is skipped, so `npm test` stays fast and offline.

## Posting safety rules

- Nothing is posted until you confirm the exact preview you are looking at.
- The preview carries a hash; if the draft changes after the preview, the old
  confirmation is refused and you must preview again.
- The backend must have `GITHUB_WRITE_ENABLED=true`; otherwise posting is refused
  (the UI shows this read-only).
- Reviews are posted as `COMMENT` only: never approve or request changes.

## AI text is untrusted

Finding text, summaries and suggestions come from an AI model (and from the code under
review). The dashboard renders all of it as plain text, never as HTML or markdown.

## Known limits

- Scans cannot be cancelled or deleted from the UI; snapshots are never deleted.
- No ZIP-to-ZIP diff and no posting of scan findings (by design).
- No rule edit form and no "why" field on rules.
- No status display for suggestion jobs.
- When logged out, navigation does a full page load (middleware serves a meta-refresh
  page to `/login`).
- Single user, single password; no multi-user support.

## Tests

```
npm test             # vitest (unit, component, route and the e2e smoke test)
npx tsc --noEmit     # type check
npm run build        # production build
```

`tests/e2e-smoke.test.ts` runs the real route handlers (and the middleware) in-process
against a fake backend on a loopback port, including the scan flow and a small ZIP upload;
no external network is used. `tests/live-upload.test.ts` is the gated real-server check
described above.
