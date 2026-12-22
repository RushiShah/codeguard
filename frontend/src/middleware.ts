import { NextResponse, type NextRequest } from "next/server";
import { COOKIE_NAME } from "@/lib/config";
import { allowedHosts, hostAllowed } from "@/lib/proxy";

/** Paths exempt from the auth redirect (the Host check still applies). */
function isPublic(pathname: string): boolean {
  return (
    pathname === "/login" ||
    pathname === "/favicon.ico" ||
    pathname === "/api" ||
    pathname.startsWith("/api/") ||
    pathname.startsWith("/_next/")
  );
}

/**
 * "Go to /login" without a Location header. Next's middleware adapter rewrites
 * any Location to its loopback-normalized form (127.0.0.1 -> localhost, which
 * switches the host and drops the session cookie's host) and throws on a
 * relative Location; a meta refresh is resolved by the browser against the
 * host it is already on.
 */
const LOGIN_PAGE =
  '<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=/login">' +
  '<title>Sign in</title><a href="/login">Sign in</a>';

export function middleware(req: NextRequest): NextResponse {
  // Raw Host header (req.nextUrl is rewritten by Next), checked on every request
  // the matcher covers, including /api/* and /login: blocks DNS rebinding.
  if (!hostAllowed(req.headers.get("host"), allowedHosts(process.env.DASHBOARD_ALLOWED_HOSTS))) {
    return NextResponse.json(
      { detail: "Misdirected request" },
      { status: 421, headers: {
          "cache-control": "no-store",
          "x-content-type-options": "nosniff",
          "x-frame-options": "DENY",
          "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
        },
      },
    );
  }

  const { pathname } = req.nextUrl;
  if (isPublic(pathname) || req.cookies.get(COOKIE_NAME)?.value) {
    return NextResponse.next();
  }
  return new NextResponse(LOGIN_PAGE, {
    status: 200,
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
      "x-frame-options": "DENY",
      "content-security-policy": "frame-ancestors 'none'",
    },
  });
}

export const config = {
  // Static assets carry no secrets; everything else (pages, /login, /api/*) gets the Host check.
  matcher: ["/((?!_next/static/|_next/image|favicon\\.ico$).*)"],
};
