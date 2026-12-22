import { NextResponse, type NextRequest } from "next/server";
import { COOKIE_NAME, backendUrl } from "@/lib/config";
import { buildTarget, csrfOk, forwardContentLength, isTimeoutError, proxyTimeoutMs, validateProxyPath } from "@/lib/proxy";
import { SECURITY_HEADERS, clearSessionCookie, configuredHosts, json, requestOrigin } from "@/lib/session";

export const dynamic = "force-dynamic";

type Ctx = { params: Promise<{ path?: string[] }> };

/** Inbound request headers that may be forwarded (everything else is dropped). */
const FORWARD_HEADERS = ["content-type", "accept"] as const;
const NULL_BODY_STATUS = new Set([101, 204, 205, 304]);

async function handle(req: NextRequest, ctx: Ctx): Promise<NextResponse> {
  // 1. Path validation before anything else (and before any network call).
  const { path: segments } = await ctx.params;
  const path = validateProxyPath(segments ?? []);
  if (path === null) return json({ detail: "Invalid path" }, 400);

  // 2. CSRF for state-changing methods.
  if (!csrfOk(req.method, req.headers, requestOrigin(req), configuredHosts())) {
    return json({ detail: "CSRF check failed" }, 403);
  }

  // 3. Session cookie.
  const token = req.cookies.get(COOKIE_NAME)?.value;
  if (!token) return json({ detail: "Not authenticated" }, 401);

  const headers = new Headers();
  for (const name of FORWARD_HEADERS) {
    const v = req.headers.get(name);
    if (v !== null) headers.set(name, v);
  }
  headers.set("authorization", `Bearer ${token}`);

  const method = req.method.toUpperCase();
  const hasBody = method !== "GET" && method !== "HEAD" && req.body !== null;
  const init: RequestInit & { duplex?: "half" } = {
    method,
    headers,
    cache: "no-store",
    redirect: "manual",
    signal: AbortSignal.timeout(proxyTimeoutMs(path, method)),
  };
  if (hasBody) {
    // The backend's upload gate needs a length (it rejects chunked bodies). Only a plain
    // digit string is forwarded; transfer-encoding never is.
    const length = forwardContentLength(req.headers.get("content-length"));
    if (length !== null) headers.set("content-length", length);
    init.body = req.body; // streamed, not buffered
    init.duplex = "half";
  }

  let res: Response;
  try {
    res = await fetch(buildTarget(backendUrl(), path, req.nextUrl.search), init);
  } catch (err) {
    if (isTimeoutError(err)) return json({ detail: "Backend timed out" }, 504);
    return json({ detail: "Backend unreachable" }, 502);
  }

  if (res.status >= 300 && res.status < 400) {
    await res.body?.cancel();
    return json({ detail: "Unexpected backend response" }, 502);
  }

  // Only content-type is taken from the backend (never set-cookie,
  // content-encoding, content-length, ...); the body was already decoded by fetch.
  const outHeaders = new Headers(SECURITY_HEADERS);
  outHeaders.set("content-type", res.headers.get("content-type") ?? "application/json");

  const body = NULL_BODY_STATUS.has(res.status) || method === "HEAD" ? null : res.body;
  if (body === null) await res.body?.cancel();
  const out = new NextResponse(body, { status: res.status, headers: outHeaders });
  if (res.status === 401) clearSessionCookie(out, req);
  return out;
}

export const GET = handle;
export const POST = handle;
export const PUT = handle;
export const PATCH = handle;
export const DELETE = handle;
