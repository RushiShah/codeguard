import { NextResponse, type NextRequest } from "next/server";
import { COOKIE_NAME } from "@/lib/config";

/** Paths that never require the session cookie (so /login can never loop). */
function isPublic(pathname: string): boolean {
  return (
    pathname === "/login" ||
    pathname === "/favicon.ico" ||
    pathname === "/api" ||
    pathname.startsWith("/api/") ||
    pathname.startsWith("/_next/")
  );
}

export function middleware(req: NextRequest): NextResponse {
  const { pathname } = req.nextUrl;
  if (isPublic(pathname) || req.cookies.get(COOKIE_NAME)?.value) {
    return NextResponse.next();
  }
  const url = req.nextUrl.clone();
  url.pathname = "/login";
  url.search = "";
  return NextResponse.redirect(url);
}

export const config = {
  // Skip static assets cheaply; isPublic() remains the authoritative check.
  matcher: ["/((?!_next/static|_next/image|favicon\\.ico).*)"],
};
