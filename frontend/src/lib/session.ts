import { NextResponse, type NextRequest } from "next/server";
import { COOKIE_NAME } from "@/lib/config";

/** JSON error/response body with caching disabled. */
export function json(body: unknown, status = 200): NextResponse {
  return NextResponse.json(body, { status, headers: { "cache-control": "no-store" } });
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
