/**
 * Pure helpers for the same-origin auth and backend-proxy route handlers.
 * No I/O here: everything is deterministic and unit-tested.
 */

/** First path segments the proxy may forward to the backend. */
export const ALLOWED_ROOTS: ReadonlySet<string> = new Set([
  "projects",
  "pulls",
  "revisions",
  "standards",
  "snapshots",
  "scans",
  "inbox",
  "auth",
]);

/**
 * Characters allowed in a single (already URL-decoded) path segment.
 * This is stricter than a deny-list: it excludes `/`, `\`, `%`, `:`, `?`, `#`,
 * whitespace, control characters and null bytes in one rule.
 */
const SEGMENT_RE = /^[A-Za-z0-9._~-]+$/;

/**
 * Return the safe, `/`-joined backend path for the given segments, or null if
 * any segment is unsafe or the path is not allow-listed.
 */
export function validateProxyPath(segments: readonly string[]): string | null {
  if (!Array.isArray(segments) || segments.length === 0) return null;
  for (const seg of segments) {
    if (typeof seg !== "string" || !SEGMENT_RE.test(seg)) return null;
    if (seg === "." || seg === "..") return null;
  }
  const [root] = segments;
  if (!ALLOWED_ROOTS.has(root)) return null;
  if (root === "auth" && !(segments.length === 2 && segments[1] === "me")) return null;
  return segments.join("/");
}

/** Host names the dashboard answers to when DASHBOARD_ALLOWED_HOSTS is unset. */
export const DEFAULT_ALLOWED_HOSTS: readonly string[] = Object.freeze(["localhost", "127.0.0.1", "[::1]"]);

/**
 * Parse DASHBOARD_ALLOWED_HOSTS (comma-separated host names, no ports).
 * Entries are trimmed and lower-cased; empty entries are ignored; an empty
 * result means the default loopback list.
 */
export function allowedHosts(env: string | undefined): string[] {
  const list = (env ?? "")
    .split(",")
    .map((h) => h.trim().toLowerCase())
    .filter((h) => h.length > 0);
  return list.length > 0 ? list : [...DEFAULT_ALLOWED_HOSTS];
}

/**
 * Strict `host[:port]` grammar: a dotted DNS/IPv4 name or a bracketed IPv6
 * literal, then an optional numeric port. No userinfo (`@`), paths, spaces,
 * backslashes or trailing dots, so look-alikes cannot sneak through.
 */
const HOST_HEADER_RE = /^(\[[0-9a-f:.]+\]|[a-z0-9-]+(?:\.[a-z0-9-]+)*)(?::(\d{1,5}))?$/i;

/** Lower-cased host name from a raw Host header value, or null if malformed. */
function hostName(hostHeader: string | null): string | null {
  if (hostHeader === null) return null;
  const m = HOST_HEADER_RE.exec(hostHeader);
  if (!m) return null;
  if (m[2] !== undefined && Number(m[2]) > 65535) return null;
  return m[1].toLowerCase();
}

/** True when the raw Host header names an allowed host (port ignored, case-insensitive). */
export function hostAllowed(hostHeader: string | null, allowed: readonly string[]): boolean {
  const name = hostName(hostHeader);
  return name !== null && allowed.includes(name);
}

/**
 * CSRF check: GET/HEAD always pass; anything else needs `x-cg-csrf: 1` and,
 * when an Origin header is present, its host must be allowed and it must equal
 * our own origin.
 */
export function csrfOk(
  method: string,
  headers: Headers,
  ownOrigin: string,
  allowed: readonly string[] = DEFAULT_ALLOWED_HOSTS,
): boolean {
  const m = method.toUpperCase();
  if (m === "GET" || m === "HEAD") return true;
  if (headers.get("x-cg-csrf") !== "1") return false;
  const origin = headers.get("origin");
  if (origin === null) return true;
  let originHost: string;
  try {
    originHost = new URL(origin).host;
  } catch {
    return false;
  }
  if (!hostAllowed(originHost, allowed)) return false;
  const a = normalizeOrigin(origin);
  return a !== null && a === normalizeOrigin(ownOrigin);
}

const LOOPBACK_HOST_RE = /^(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])$/;

/**
 * Canonical `scheme://host[:port]` for comparison, or null if unparseable.
 * Loopback host names map to "localhost" because Next rewrites them that way in
 * `req.nextUrl` (a browser on http://127.0.0.1:3000 sends that exact Origin).
 */
function normalizeOrigin(value: string): string | null {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  const host = LOOPBACK_HOST_RE.test(url.hostname) ? "localhost" : url.hostname;
  return `${url.protocol}//${host}${url.port ? `:${url.port}` : ""}`;
}

/** Join a backend base URL (no trailing slash), a validated path and a query string. */
export function buildTarget(base: string, path: string, search: string): string {
  let query = search;
  if (query && !query.startsWith("?")) query = `?${query}`;
  if (query === "?") query = "";
  return `${base}/${path}${query}`;
}

export const DEFAULT_MAX_AGE = 8 * 3600;
const MAX_MAX_AGE = 7 * 86400;

/**
 * Cookie max-age (seconds) from the JWT `exp` claim. The token is NOT verified:
 * this only decides how long the browser keeps the cookie; the backend verifies.
 * Falls back to 8h when exp is absent, malformed or in the past; caps at 7 days.
 */
export function decodeJwtMaxAge(token: string, nowSeconds: number = Math.floor(Date.now() / 1000)): number {
  try {
    const parts = token.split(".");
    if (parts.length !== 3) return DEFAULT_MAX_AGE;
    const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    if (!/^[A-Za-z0-9+/]*={0,2}$/.test(b64)) return DEFAULT_MAX_AGE;
    const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
    const claims: unknown = JSON.parse(atob(padded));
    if (typeof claims !== "object" || claims === null) return DEFAULT_MAX_AGE;
    const exp = (claims as { exp?: unknown }).exp;
    if (typeof exp !== "number" || !Number.isFinite(exp)) return DEFAULT_MAX_AGE;
    const left = Math.floor(exp - nowSeconds);
    if (left <= 0) return DEFAULT_MAX_AGE;
    return Math.min(left, MAX_MAX_AGE);
  } catch {
    return DEFAULT_MAX_AGE;
  }
}

/** True when a fetch rejection was caused by our timeout signal. */
export function isTimeoutError(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    "name" in err &&
    ((err as { name: unknown }).name === "TimeoutError" || (err as { name: unknown }).name === "AbortError")
  );
}

export const BACKEND_TIMEOUT_MS = 15_000;

/** Archive/clone uploads can take minutes; everything else keeps the short timeout. */
export const SNAPSHOT_TIMEOUT_MS = 300_000;
const SNAPSHOT_POST_RE = /^projects\/[A-Za-z0-9._~-]+\/snapshots\/(?:zip|github)$/;

/** Backend timeout (ms) for a validated proxy path and HTTP method. */
export function proxyTimeoutMs(path: string, method: string): number {
  return method.toUpperCase() === "POST" && SNAPSHOT_POST_RE.test(path)
    ? SNAPSHOT_TIMEOUT_MS
    : BACKEND_TIMEOUT_MS;
}

const CONTENT_LENGTH_RE = /^\d{1,12}$/;

/**
 * The inbound content-length to forward with a request body (the backend's upload
 * size gate rejects chunked bodies), or null unless it is a plain digit string.
 */
export function forwardContentLength(value: string | null): string | null {
  return value !== null && CONTENT_LENGTH_RE.test(value) ? value : null;
}
