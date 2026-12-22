import type { NextRequest } from "next/server";
import { csrfOk } from "@/lib/proxy";
import { clearSessionCookie, configuredHosts, json, requestOrigin } from "@/lib/session";

export const dynamic = "force-dynamic";

/**
 * Clears the session cookie. This is client-side only: the backend JWT stays
 * valid until its exp (the backend has no revocation list).
 */
export async function POST(req: NextRequest) {
  if (!csrfOk(req.method, req.headers, requestOrigin(req), configuredHosts())) {
    return json({ detail: "CSRF check failed" }, 403);
  }
  const out = json({ ok: true });
  clearSessionCookie(out, req);
  return out;
}
