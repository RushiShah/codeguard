import { NextResponse, type NextRequest } from "next/server";
import { COOKIE_NAME } from "@/lib/config";
import { allowedHosts, hostAllowed } from "@/lib/proxy";

/** Headers added to every response produced by the API route handlers. */
export const SECURITY_HEADERS: Readonly<Record<string, string>> = Object.freeze({
  "cache-control": "no-store",
  "x-content-type-options": "nosniff",
  "content-security-policy": "default-src 'none'; sandbox",
});

/** JSON response with caching disabled and the security headers set. */
export function json(body: unknown, status = 200): NextResponse {
  return NextResponse.json(body, { status, headers: { ...SECURITY_HEADERS } });
}

/** The configured host allow-list (server env DASHBOARD_ALLOWED_HOSTS). */
export function configuredHosts(): string[] {
  return allowedHosts(process.env.DASHBOARD_ALLOWED_HOSTS);
}

/**
 * The request's own origin for CSRF comparison. Uses the raw Host header when
 * it is allow-listed (Next rewrites loopback hosts in nextUrl, and nextUrl is
 * built from the bind address, not what the browser used); otherwise the
 * nextUrl origin, which will then fail csrfOk's allow-list check for any
 * foreign Origin anyway.
 */
export function requestOrigin(req: NextRequest): string {
  const host = req.headers.get("host");
  if (hostAllowed(host, configuredHosts())) return `${req.nextUrl.protocol}//${host}`;
  return req.nextUrl.origin;
}

export class BodyTooLarge extends Error {}

/**
 * Read the request body as text, refusing (BodyTooLarge) as soon as more than
 * `limit` bytes arrive, whether or not content-length was declared.
 */
export async function readLimitedText(req: NextRequest, limit: number): Promise<string> {
  const declared = req.headers.get("content-length");
  if (declared !== null && (!/^\d+$/.test(declared) || Number(declared) > limit)) throw new BodyTooLarge();
  if (req.body === null) return "";
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > limit) {
      await reader.cancel();
      throw new BodyTooLarge();
    }
    chunks.push(value);
  }
  const buf = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) {
    buf.set(c, off);
    off += c.byteLength;
  }
  return new TextDecoder().decode(buf);
}

function isHttps(req: NextRequest): boolean {
  return req.nextUrl.protocol === "https:";
}

export function setSessionCookie(res: NextResponse, req: NextRequest, token: string, maxAge: number): void {
  res.cookies.set({
    name: COOKIE_NAME,
    value: token,
    httpOnly: true,
    sameSite: "strict",
    path: "/",
    secure: isHttps(req),
    maxAge,
  });
}

export function clearSessionCookie(res: NextResponse, req: NextRequest): void {
  res.cookies.set({
    name: COOKIE_NAME,
    value: "",
    httpOnly: true,
    sameSite: "strict",
    path: "/",
    secure: isHttps(req),
    maxAge: 0,
  });
}
