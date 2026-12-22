// @vitest-environment node
import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";
import { middleware } from "@/middleware";

const ORIGIN = "http://127.0.0.1:3000";

function run(path: string, cookie?: string) {
  const headers: Record<string, string> = cookie ? { cookie } : {};
  return middleware(new NextRequest(`${ORIGIN}${path}`, { headers }));
}

describe("middleware", () => {
  it.each(["/", "/projects", "/standards", "/pulls/abc?x=1"])(
    "redirects %s to /login without the cookie",
    (path) => {
      const res = run(path);
      expect(res.status).toBe(307);
      expect(new URL(res.headers.get("location") ?? "").pathname).toBe("/login");
    },
  );

  it.each(["/login", "/api/auth/login", "/api/backend/inbox", "/_next/static/x.js", "/favicon.ico"])(
    "does not guard %s",
    (path) => {
      const res = run(path);
      expect(res.headers.get("location")).toBeNull();
      expect(res.headers.get("x-middleware-next")).toBe("1");
    },
  );

  it("lets requests with the cookie through", () => {
    const res = run("/projects", "cg_token=abc");
    expect(res.headers.get("location")).toBeNull();
    expect(res.headers.get("x-middleware-next")).toBe("1");
  });

  it("treats an empty cookie as absent", () => {
    const res = run("/", "cg_token=");
    expect(new URL(res.headers.get("location") ?? "").pathname).toBe("/login");
  });

  it("guards look-alike paths", () => {
    expect(new URL(run("/loginx").headers.get("location") ?? "").pathname).toBe("/login");
    expect(new URL(run("/apix").headers.get("location") ?? "").pathname).toBe("/login");
  });
});
