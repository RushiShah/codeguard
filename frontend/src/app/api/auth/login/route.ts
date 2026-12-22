import type { NextRequest } from "next/server";
import { backendUrl } from "@/lib/config";
import { BACKEND_TIMEOUT_MS, csrfOk, decodeJwtMaxAge, isTimeoutError } from "@/lib/proxy";
import { json, setSessionCookie } from "@/lib/session";

export const dynamic = "force-dynamic";

const NOT_CONFIGURED = "Authentication is not configured";

export async function POST(req: NextRequest) {
  if (!csrfOk(req.method, req.headers, req.nextUrl.origin)) {
    return json({ detail: "CSRF check failed" }, 403);
  }

  let password: unknown;
  try {
    const body: unknown = await req.json();
    password = typeof body === "object" && body !== null ? (body as { password?: unknown }).password : undefined;
  } catch {
    return json({ detail: "Invalid request" }, 400);
  }
  if (typeof password !== "string" || password.length === 0) {
    return json({ detail: "Invalid request" }, 400);
  }

  let res: Response;
  try {
    res = await fetch(`${backendUrl()}/auth/login`, {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify({ password }),
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(BACKEND_TIMEOUT_MS),
    });
  } catch (err) {
    if (isTimeoutError(err)) return json({ detail: "Backend timed out" }, 504);
    return json({ detail: "Backend unreachable" }, 502);
  }

  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }

  if (res.status === 401) return json({ detail: "Invalid password" }, 401);
  if (res.status === 503) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    return json({ detail: typeof detail === "string" ? detail : NOT_CONFIGURED }, 503);
  }
  if (res.status !== 200) return json({ detail: "Login failed" }, 502);

  const token = (data as { token?: unknown } | null)?.token;
  if (typeof token !== "string" || token.length === 0) {
    return json({ detail: "Invalid backend response" }, 502);
  }

  const out = json({ ok: true });
  setSessionCookie(out, req, token, decodeJwtMaxAge(token));
  return out;
}
