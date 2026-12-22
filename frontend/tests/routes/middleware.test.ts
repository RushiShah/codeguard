// @vitest-environment node
import { NextRequest } from "next/server";
import { afterEach, describe, expect, it } from "vitest";
import { config, middleware } from "@/middleware";

const ORIGIN = "http://127.0.0.1:3000";

function run(path: string, { cookie, host = "127.0.0.1:3000" }: { cookie?: string; host?: string | null } = {}) {
  const headers: Record<string, string> = {};
  if (cookie) headers.cookie = cookie;
  if (host !== null) headers.host = host;
  return middleware(new NextRequest(`${ORIGIN}${path}`, { headers }));
}

async function expectLoginRedirect(res: Response) {
  expect(res.status).toBe(200);
  // No Location header: Next would rewrite 127.0.0.1 to localhost (host switch).
  expect(res.headers.get("location")).toBeNull();
  expect(res.headers.get("x-middleware-next")).toBeNull();
  expect(res.headers.get("x-middleware-rewrite")).toBeNull();
  expect(res.headers.get("content-type")).toMatch(/^text\/html/);
  expect(res.headers.get("cache-control")).toBe("no-store");
  const html = await res.text();
  expect(html).toContain('<meta http-equiv="refresh" content="0;url=/login">');
  expect(html).toContain('href="/login"');
}

function expectNext(res: Response) {
  expect(res.headers.get("location")).toBeNull();
  expect(res.headers.get("x-middleware-next")).toBe("1");
}

const savedEnv = process.env.DASHBOARD_ALLOWED_HOSTS;
afterEach(() => {
  if (savedEnv === undefined) delete process.env.DASHBOARD_ALLOWED_HOSTS;
  else process.env.DASHBOARD_ALLOWED_HOSTS = savedEnv;
});

describe("middleware auth redirect", () => {
  it.each(["/", "/projects", "/standards", "/pulls/abc?x=1"])(
    "sends %s to /login without the cookie, keeping the host",
    async (path) => {
      await expectLoginRedirect(run(path));
    },
  );

  it.each(["/login", "/api/auth/login", "/api/backend/inbox", "/api", "/_next/static/x.js", "/favicon.ico"])(
    "does not guard %s",
    (path) => {
      expectNext(run(path));
    },
  );

  it("lets requests with the cookie through", () => {
    expectNext(run("/projects", { cookie: "cg_token=abc" }));
  });

  it("treats an empty cookie as absent", async () => {
    await expectLoginRedirect(run("/", { cookie: "cg_token=" }));
  });

  it("guards look-alike paths", async () => {
    await expectLoginRedirect(run("/loginx"));
    await expectLoginRedirect(run("/apix"));
  });
});

describe("middleware host allow-list", () => {
  it.each(["localhost:3000", "127.0.0.1:3000", "[::1]:3000", "LOCALHOST:3000"])("allows Host %j", (host) => {
    expectNext(run("/login", { host }));
  });

  it.each([
    ["/api/auth/login", "evil.test:3000"],
    ["/", "evil.test:3000"],
    ["/api/backend/inbox", "localhost.evil.test:3000"],
    ["/login", "127.0.0.1.evil.test"],
    ["/projects", "localhost@evil.test"],
  ])("returns 421 for %s with Host %j", async (path, host) => {
    const res = run(path, { host, cookie: "cg_token=abc" });
    expect(res.status).toBe(421);
    expect(await res.json()).toEqual({ detail: "Misdirected request" });
    expect(res.headers.get("x-middleware-next")).toBeNull();
  });

  it("421 response denies framing", () => {
    const res = run("/", { host: "evil.test" });
    expect(res.headers.get("x-frame-options")).toBe("DENY");
    expect(res.headers.get("content-security-policy")).toBe("default-src 'none'; frame-ancestors 'none'");
  });

  it("login meta-refresh page denies framing", () => {
    const res = run("/");
    expect(res.headers.get("x-frame-options")).toBe("DENY");
    expect(res.headers.get("content-security-policy")).toContain("frame-ancestors 'none'");
  });

  it("returns 421 when the Host header is missing", () => {
    expect(run("/", { host: null }).status).toBe(421);
  });

  it("honours DASHBOARD_ALLOWED_HOSTS", () => {
    process.env.DASHBOARD_ALLOWED_HOSTS = "dash.lan";
    expectNext(run("/login", { host: "dash.lan:3000" }));
    expect(run("/login", { host: "localhost:3000" }).status).toBe(421);
  });

  it("does not trust the (normalized) URL host", () => {
    // URL says 127.0.0.1 but the raw Host header is the attacker's.
    expect(run("/api/auth/login", { host: "evil.test" }).status).toBe(421);
  });
});

describe("middleware matcher", () => {
  const re = new RegExp(`^${config.matcher[0]}$`);
  it.each(["/", "/login", "/api/auth/login", "/api/backend/inbox", "/projects", "/_next/data/x.json", "/favicon.ico.evil"])(
    "runs on %s",
    (p) => {
      expect(re.test(p)).toBe(true);
    },
  );
  it.each(["/_next/static/chunks/a.js", "/_next/image", "/favicon.ico"])("skips %s", (p) => {
    expect(re.test(p)).toBe(false);
  });
});
