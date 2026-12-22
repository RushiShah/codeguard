// @vitest-environment node
import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DELETE, GET, PATCH, POST, PUT } from "@/app/api/backend/[...path]/route";

const ORIGIN = "http://127.0.0.1:3000";
const fetchMock = vi.fn();

function req(
  method: string,
  path: string,
  { headers = {}, body, cookie = "cg_token=TOKEN123" }: { headers?: Record<string, string>; body?: string; cookie?: string | null } = {},
) {
  const h: Record<string, string> = { ...headers };
  if (cookie) h.cookie = cookie;
  return new NextRequest(`${ORIGIN}/api/backend/${path}`, { method, headers: h, body });
}

function ctx(segments: string[]) {
  return { params: Promise.resolve({ path: segments }) };
}

function jsonRes(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "set-cookie": "evil=1", "x-internal": "1" },
  });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  process.env.BACKEND_URL = "http://backend.test:8000";
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete process.env.BACKEND_URL;
});

describe("backend proxy", () => {
  it("forwards GET with the bearer token, query string and only safe headers", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, [{ id: 1 }]));
    const r = req("GET", "projects?limit=5&x=a%20b", {
      headers: { accept: "application/json", "x-forwarded-for": "1.2.3.4", authorization: "Bearer other" },
    });

    const res = await GET(r, ctx(["projects"]));

    expect(res.status).toBe(200);
    expect(await res.json()).toEqual([{ id: 1 }]);
    expect(res.headers.get("content-type")).toBe("application/json");
    expect(res.headers.get("set-cookie")).toBeNull();
    expect(res.headers.get("x-internal")).toBeNull();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://backend.test:8000/projects?limit=5&x=a%20b");
    expect(init.method).toBe("GET");
    const sent = new Headers(init.headers);
    expect(sent.get("authorization")).toBe("Bearer TOKEN123");
    expect(sent.get("accept")).toBe("application/json");
    expect(sent.get("cookie")).toBeNull();
    expect(sent.get("host")).toBeNull();
    expect(sent.get("x-forwarded-for")).toBeNull();
    expect(init.body ?? null).toBeNull();
    expect(init.redirect).toBe("manual");
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  it("streams a POST body with content-type", async () => {
    fetchMock.mockResolvedValue(jsonRes(201, { ok: 1 }));
    const r = req("POST", "projects", {
      headers: { "x-cg-csrf": "1", "content-type": "application/json", origin: ORIGIN },
      body: JSON.stringify({ name: "p" }),
    });

    const res = await POST(r, ctx(["projects"]));

    expect(res.status).toBe(201);
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe("POST");
    expect(init.duplex).toBe("half");
    expect(await new Response(init.body).text()).toBe(JSON.stringify({ name: "p" }));
    const sent = new Headers(init.headers);
    expect(sent.get("content-type")).toBe("application/json");
    expect(sent.get("x-cg-csrf")).toBeNull();
    expect(sent.get("origin")).toBeNull();
  });

  it.each([
    ["PUT", PUT],
    ["PATCH", PATCH],
    ["DELETE", DELETE],
  ] as const)("forwards %s", async (method, handler) => {
    fetchMock.mockResolvedValue(jsonRes(200, {}));
    const res = await handler(req(method, "standards/rules/x", { headers: { "x-cg-csrf": "1" } }), ctx(["standards", "rules", "x"]));
    expect(res.status).toBe(200);
    expect(fetchMock.mock.calls[0][1].method).toBe(method);
  });

  it("passes error statuses and bodies through", async () => {
    fetchMock.mockResolvedValue(jsonRes(409, { detail: "Preview is stale" }));
    const res = await POST(req("POST", "revisions/x/approve", { headers: { "x-cg-csrf": "1" } }), ctx(["revisions", "x", "approve"]));
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ detail: "Preview is stale" });
  });

  it("handles a 204 without a body", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const res = await DELETE(req("DELETE", "standards/rules/x", { headers: { "x-cg-csrf": "1" } }), ctx(["standards", "rules", "x"]));
    expect(res.status).toBe(204);
    expect(await res.text()).toBe("");
  });

  it("clears the cookie when the backend says 401", async () => {
    fetchMock.mockResolvedValue(jsonRes(401, { detail: "Not authenticated" }));
    const res = await GET(req("GET", "inbox"), ctx(["inbox"]));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ detail: "Not authenticated" });
    const cookie = res.headers.get("set-cookie") ?? "";
    expect(cookie).toMatch(/^cg_token=;/);
    expect(cookie).toMatch(/Max-Age=0/i);
  });

  it("returns 401 without calling fetch when the cookie is missing", async () => {
    const res = await GET(req("GET", "inbox", { cookie: null }), ctx(["inbox"]));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ detail: "Not authenticated" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    [[".."]],
    [["projects", "..", "x"]],
    [["projects%2e%2e"]],
    [["a/b"]],
    [["http:", "evil"]],
    [["auth", "login"]],
    [["admin"]],
    [[]],
  ])("returns 400 without calling fetch for %j", async (segments) => {
    const res = await GET(req("GET", "x"), ctx(segments));
    expect(res.status).toBe(400);
    expect(await res.json()).toEqual({ detail: "Invalid path" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a bad path even without a cookie or CSRF header", async () => {
    const res = await POST(req("POST", "x", { cookie: null }), ctx(["admin"]));
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("returns 403 without calling fetch when the CSRF header is missing", async () => {
    const res = await POST(req("POST", "projects", { body: "{}" }), ctx(["projects"]));
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("returns 403 for a foreign Origin", async () => {
    const res = await DELETE(
      req("DELETE", "projects/x", { headers: { "x-cg-csrf": "1", origin: "http://evil.test" } }),
      ctx(["projects", "x"]),
    );
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("returns 502 when the backend is unreachable", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    const res = await GET(req("GET", "inbox"), ctx(["inbox"]));
    expect(res.status).toBe(502);
    expect(await res.json()).toEqual({ detail: "Backend unreachable" });
  });

  it("returns 504 on timeout", async () => {
    fetchMock.mockRejectedValue(new DOMException("timed out", "TimeoutError"));
    const res = await GET(req("GET", "inbox"), ctx(["inbox"]));
    expect(res.status).toBe(504);
    expect(await res.json()).toEqual({ detail: "Backend timed out" });
  });

  it("does not pass backend redirects to the browser", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 307, headers: { location: "http://backend.test:8000/projects/" } }));
    const res = await GET(req("GET", "projects"), ctx(["projects"]));
    expect(res.status).toBe(502);
    expect(res.headers.get("location")).toBeNull();
  });
});
