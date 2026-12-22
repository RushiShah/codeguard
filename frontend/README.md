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
  `inbox`, and `auth/me`. Path segments are validated strictly (no `..`, encoded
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
  now, and add a GitHub project. Privacy mode is shown read-only.
- **Standards** (`/standards`): packs and rules, enable/disable, and suggested rules
  generated from your code.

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

- No ZIP upload UI (use the backend API).
- No whole-codebase scan UI.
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

`tests/e2e-smoke.test.ts` runs the real route handlers against an in-process fake
backend on a loopback port; no external network is used.
