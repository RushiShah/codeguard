// @vitest-environment node
import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { POST as login } from "@/app/api/auth/login/route";
import { POST as logout } from "@/app/api/auth/logout/route";

const ORIGIN = "http://127.0.0.1:3000";
const fetchMock = vi.fn();

function b64(o: unknown): string {
  return Buffer.from(JSON.stringify(o)).toString("base64url");
}
function token(exp: number): string {
  return `${b64({ alg: "HS256", typ: "JWT" })}.${b64({ sub: "admin", exp })}.sig`;
}

function loginReq(body: unknown, headers: Record<string, string> = { "x-cg-csrf": "1" }, url = `${ORIGIN}/api/auth/login`) {
  return new NextRequest(url, {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: typeof body === "string" ? body : JSON.stringify(body),
  });
}

function jsonRes(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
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

describe("POST /api/auth/login", () => {
  it("sets an httpOnly SameSite=Strict cookie and never returns the token", async () => {
    const tok = token(Math.floor(Date.now() / 1000) + 3600);
    fetchMock.mockResolvedValue(jsonRes(200, { token: tok }));

    const res = await login(loginReq({ password: "pw" }));

    expect(res.status).toBe(200);
    const text = await res.text();
    expect(JSON.parse(text)).toEqual({ ok: true });
    expect(text).not.toContain(tok);
    const cookie = res.headers.get("set-cookie") ?? "";
    expect(cookie).toContain(`cg_token=${tok}`);
    expect(cookie).toMatch(/HttpOnly/i);
    expect(cookie).toMatch(/SameSite=Strict/i);
    expect(cookie).toMatch(/Path=\//);
    expect(cookie).not.toMatch(/Secure/i);
    const maxAge = Number(/Max-Age=(\d+)/i.exec(cookie)?.[1]);
    expect(maxAge).toBeGreaterThan(3500);
    expect(maxAge).toBeLessThanOrEqual(3600);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://backend.test:8000/auth/login");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ password: "pw" });
  });

  it("sets Secure when the request is https", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { token: "x.y.z" }));
    const res = await login(
      loginReq({ password: "pw" }, { "x-cg-csrf": "1" }, "https://dash.test/api/auth/login"),
    );
    const cookie = res.headers.get("set-cookie") ?? "";
    expect(cookie).toMatch(/Secure/i);
    expect(cookie).toMatch(/Max-Age=28800/i);
  });

  it("maps 401 to Invalid password without a cookie", async () => {
    fetchMock.mockResolvedValue(jsonRes(401, { detail: "Invalid credentials" }));
    const res = await login(loginReq({ password: "bad" }));
    expect(res.status).toBe(401);
    expect(await res.json()).toEqual({ detail: "Invalid password" });
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("passes the backend 503 detail", async () => {
    fetchMock.mockResolvedValue(jsonRes(503, { detail: "Authentication is not configured" }));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.status).toBe(503);
    expect(await res.json()).toEqual({ detail: "Authentication is not configured" });
  });

  it("uses a fixed message when the 503 detail is not a string", async () => {
    fetchMock.mockResolvedValue(jsonRes(503, { detail: { evil: "<script>" } }));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.status).toBe(503);
    expect(await res.json()).toEqual({ detail: "Authentication is not configured" });
  });

  it("returns 502 when the backend is unreachable", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.status).toBe(502);
    expect(await res.json()).toEqual({ detail: "Backend unreachable" });
  });

  it("returns 504 on timeout", async () => {
    fetchMock.mockRejectedValue(new DOMException("timed out", "TimeoutError"));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.status).toBe(504);
    expect(await res.json()).toEqual({ detail: "Backend timed out" });
  });

  it("returns 502 when a 200 has no token, without a cookie", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { nope: 1 }));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.status).toBe(502);
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("requires the CSRF header", async () => {
    const res = await login(loginReq({ password: "pw" }, {}));
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a foreign Origin", async () => {
    const res = await login(loginReq({ password: "pw" }, { "x-cg-csrf": "1", origin: "http://evil.test" }));
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a bad body without echoing it", async () => {
    const res = await login(loginReq("{not json SECRET"));
    expect(res.status).toBe(400);
    expect(await res.text()).not.toContain("SECRET");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a declared body over 4096 bytes with 413", async () => {
    const r = new NextRequest(`${ORIGIN}/api/auth/login`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-cg-csrf": "1", "content-length": "5000" },
      body: JSON.stringify({ password: "x".repeat(4980) }),
    });
    const res = await login(r);
    expect(res.status).toBe(413);
    expect(await res.json()).toEqual({ detail: "Request too large" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects an undeclared (streamed) body over 4096 bytes with 413", async () => {
    const big = JSON.stringify({ password: "y".repeat(10_000) });
    const r = new NextRequest(`${ORIGIN}/api/auth/login`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-cg-csrf": "1" },
      body: new Blob([big]).stream(),
      duplex: "half",
    } as ConstructorParameters<typeof NextRequest>[1]);
    const res = await login(r);
    expect(res.status).toBe(413);
    expect(await res.text()).not.toContain("yyyy");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a password longer than 1024 characters with 400", async () => {
    const res = await login(loginReq({ password: "z".repeat(1025) }));
    expect(res.status).toBe(400);
    expect(await res.json()).toEqual({ detail: "Invalid request" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("accepts a 1024-character password", async () => {
    fetchMock.mockResolvedValue(jsonRes(401, { detail: "Invalid credentials" }));
    const res = await login(loginReq({ password: "z".repeat(1024) }));
    expect(res.status).toBe(401);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("caps the cookie at 7 days for a far-future exp", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { token: token(Math.floor(Date.now() / 1000) + 30 * 86400) }));
    const res = await login(loginReq({ password: "pw" }));
    expect(res.headers.get("set-cookie")).toMatch(/Max-Age=604800/i);
  });

  it("rejects a non-string password", async () => {
    const res = await login(loginReq({ password: 123 }));
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("POST /api/auth/logout", () => {
  it("clears the cookie", async () => {
    const req = new NextRequest(`${ORIGIN}/api/auth/logout`, {
      method: "POST",
      headers: { "x-cg-csrf": "1", cookie: "cg_token=abc" },
    });
    const res = await logout(req);
    expect(res.status).toBe(200);
    const cookie = res.headers.get("set-cookie") ?? "";
    expect(cookie).toMatch(/^cg_token=;/);
    expect(cookie).toMatch(/Max-Age=0/i);
    expect(cookie).toMatch(/Path=\//);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("requires the CSRF header", async () => {
    const req = new NextRequest(`${ORIGIN}/api/auth/logout`, { method: "POST" });
    const res = await logout(req);
    expect(res.status).toBe(403);
    expect(res.headers.get("set-cookie")).toBeNull();
  });
});
