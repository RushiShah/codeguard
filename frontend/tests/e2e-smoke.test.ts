// @vitest-environment node
import http from "node:http";
import type { AddressInfo } from "node:net";
import { NextRequest } from "next/server";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { POST as login } from "@/app/api/auth/login/route";
import { POST as logout } from "@/app/api/auth/logout/route";
import { GET, POST } from "@/app/api/backend/[...path]/route";
import { middleware } from "@/middleware";

const ORIGIN = "http://127.0.0.1:3000";
const PASSWORD = "pw-for-test";

type Seen = { method: string; url: string; authorization: string | undefined };
const seen: Seen[] = [];
let server: http.Server;
let expireTokens = false;

function b64url(o: unknown): string {
  return Buffer.from(JSON.stringify(o)).toString("base64url");
}
const TOKEN = `${b64url({ alg: "HS256", typ: "JWT" })}.${b64url({ sub: "admin", exp: Math.floor(Date.now() / 1000) + 12 * 3600 })}.sig`;

function send(res: http.ServerResponse, status: number, body: unknown) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

beforeAll(async () => {
  server = http.createServer((req, res) => {
    seen.push({ method: req.method ?? "", url: req.url ?? "", authorization: req.headers.authorization });
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const url = req.url ?? "";
      if (url === "/auth/login" && req.method === "POST") {
        let pw: unknown;
        try {
          pw = (JSON.parse(Buffer.concat(chunks).toString()) as { password?: unknown }).password;
        } catch {
          pw = undefined;
        }
        return pw === PASSWORD ? send(res, 200, { token: TOKEN }) : send(res, 401, { detail: "bad" });
      }
      if (req.headers.authorization !== `Bearer ${TOKEN}` || expireTokens) return send(res, 401, { detail: "unauthorized" });
      if (url === "/auth/me") return send(res, 200, { sub: "admin" });
      if (url === "/inbox") return send(res, 200, [{ id: "pr-1", title: "Fake PR" }]);
      if (url === "/projects") return send(res, 200, [{ id: "p-1", name: "Fake project" }]);
      return send(res, 404, { detail: "nf" });
    });
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  process.env.BACKEND_URL = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

afterAll(async () => {
  delete process.env.BACKEND_URL;
  await new Promise<void>((r) => server.close(() => r()));
});

const hdr = (extra: Record<string, string> = {}) => ({ host: "127.0.0.1:3000", ...extra });
const ctx = (segments: string[]) => ({ params: Promise.resolve({ path: segments }) });

function loginReq(password: string, csrf = true) {
  return new NextRequest(`${ORIGIN}/api/auth/login`, {
    method: "POST",
    headers: hdr({ "content-type": "application/json", ...(csrf ? { "x-cg-csrf": "1" } : {}) }),
    body: JSON.stringify({ password }),
  });
}

function proxyReq(method: string, path: string, cookie: string | null, extra: Record<string, string> = {}, body?: string) {
  return new NextRequest(`${ORIGIN}/api/backend/${path}`, {
    method,
    headers: hdr({ ...(cookie ? { cookie } : {}), ...extra }),
    body,
  });
}

describe("dashboard auth + proxy against a fake backend", () => {
  let cookie = "";

  it("login sets an httpOnly SameSite=Strict cookie and never returns the token", async () => {
    const res = await login(loginReq(PASSWORD));
    expect(res.status).toBe(200);
    const text = await res.text();
    expect(text).not.toContain(TOKEN);
    expect(text).not.toContain("token");
    const set = res.headers.get("set-cookie") ?? "";
    expect(set).toMatch(/httponly/i);
    expect(set).toMatch(/samesite=strict/i);
    cookie = `cg_token=${TOKEN}`;
    expect(set).toContain(`cg_token=${TOKEN}`);
  });

  it("a wrong password is 401 with no cookie", async () => {
    const res = await login(loginReq("nope"));
    expect(res.status).toBe(401);
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("proxies GET /inbox with the issued token as the bearer", async () => {
    const res = await GET(proxyReq("GET", "inbox", cookie), ctx(["inbox"]));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual([{ id: "pr-1", title: "Fake PR" }]);
    const last = seen[seen.length - 1];
    expect(last).toMatchObject({ method: "GET", url: "/inbox", authorization: `Bearer ${TOKEN}` });
    const me = await GET(proxyReq("GET", "auth/me", cookie), ctx(["auth", "me"]));
    expect(me.status).toBe(200);
    const pr = await GET(proxyReq("GET", "projects", cookie), ctx(["projects"]));
    expect(pr.status).toBe(200);
  });

  it("no cookie -> 401 and the fake sees nothing", async () => {
    const before = seen.length;
    const res = await GET(proxyReq("GET", "inbox", null), ctx(["inbox"]));
    expect(res.status).toBe(401);
    expect(seen.length).toBe(before);
  });

  it.each([
    [[".."]],
    [["projects", ".."]],
    [["%2e%2e", "auth", "login"]],
    [["projects", "%2e%2e", "admin"]],
    [["auth", "login"]],
    [["admin"]],
  ])("blocked path %j never reaches the fake", async (segments) => {
    const before = seen.length;
    const res = await GET(proxyReq("GET", segments.join("/"), cookie), ctx(segments));
    expect(res.status).toBe(400);
    expect(seen.length).toBe(before);
  });

  it("POST without the CSRF header -> 403 and never reaches the fake", async () => {
    const before = seen.length;
    const res = await POST(proxyReq("POST", "projects", cookie, { "content-type": "application/json" }, "{}"), ctx(["projects"]));
    expect(res.status).toBe(403);
    expect(seen.length).toBe(before);
  });

  it("login without the CSRF header -> 403 and never reaches the fake", async () => {
    const before = seen.length;
    const res = await login(loginReq(PASSWORD, false));
    expect(res.status).toBe(403);
    expect(seen.length).toBe(before);
  });

  it("a disallowed Host is rejected by the middleware (421)", () => {
    const res = middleware(new NextRequest(`${ORIGIN}/api/backend/inbox`, { headers: { host: "evil.example.com" } }));
    expect(res.status).toBe(421);
    const ok = middleware(new NextRequest(`${ORIGIN}/api/backend/inbox`, { headers: { host: "localhost:3000" } }));
    expect(ok.status).not.toBe(421);
  });

  it("logout clears the cookie", async () => {
    const res = await logout(
      new NextRequest(`${ORIGIN}/api/auth/logout`, { method: "POST", headers: hdr({ "x-cg-csrf": "1", cookie }) }),
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("set-cookie") ?? "").toMatch(/cg_token=;|max-age=0/i);
  });

  it("a backend 401 clears the cookie", async () => {
    expireTokens = true;
    let res: Response;
    try {
      res = await GET(proxyReq("GET", "inbox", cookie), ctx(["inbox"]));
    } finally {
      expireTokens = false;
    }
    expect(res.status).toBe(401);
    const set = res.headers.get("set-cookie") ?? "";
    expect(set).toMatch(/cg_token=;/);
    expect(set).toMatch(/max-age=0/i);
  });
});
