import type { NextRequest } from "next/server";
import { csrfOk } from "@/lib/proxy";
import { clearSessionCookie, json } from "@/lib/session";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest) {
  if (!csrfOk(req.method, req.headers, req.nextUrl.origin)) {
    return json({ detail: "CSRF check failed" }, 403);
  }
  const out = json({ ok: true });
  clearSessionCookie(out, req);
  return out;
}
