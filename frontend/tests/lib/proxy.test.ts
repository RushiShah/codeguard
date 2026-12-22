import { describe, expect, it } from "vitest";
import {
  DEFAULT_ALLOWED_HOSTS,
  allowedHosts,
  buildTarget,
  csrfOk,
  decodeJwtMaxAge,
  forwardContentLength,
  hostAllowed,
  proxyTimeoutMs,
  BACKEND_TIMEOUT_MS,
  validateProxyPath,
} from "@/lib/proxy";

const UUID = "3f2b8c1e-9a4d-4e6f-8b7a-1c2d3e4f5a6b";

describe("validateProxyPath", () => {
  it.each([
    [["projects"], "projects"],
    [["revisions", UUID, "review", "preview"], `revisions/${UUID}/review/preview`],
    [["auth", "me"], "auth/me"],
    [["inbox"], "inbox"],
    [["pulls", UUID], `pulls/${UUID}`],
    [["standards", "packs"], "standards/packs"],
    [["snapshots", UUID], `snapshots/${UUID}`],
    [["scans", UUID, "top"], `scans/${UUID}/top`],
    [["scans", UUID, "export.md"], `scans/${UUID}/export.md`],
  ])("accepts %j", (segments, expected) => {
    expect(validateProxyPath(segments)).toBe(expected);
  });

  it.each([
    [[".."]],
    [["."]],
    [["projects", "..", "x"]],
    [["projects", "."]],
    [["scans", "..", "x"]],
    [["projects%2e%2e"]],
    [["projects", "%2e%2e"]],
    [["a/b"]],
    [["projects", "a/b"]],
    [["http:", "evil"]],
    [["projects", "http:"]],
    [["auth", "login"]],
    [["auth"]],
    [["auth", "me", "x"]],
    [["admin"]],
    [["Projects"]],
    [[]],
    [["projects", ""]],
    [["standards", "\\x"]],
    [["projects", "a\u0000b"]],
    [["projects", "a\nb"]],
    [["projects", "a?b"]],
    [["projects", "a#b"]],
    [["projects", "a b"]],
    [["\uFF0E\uFF0E"]],
    [["projects", "\uFF0E\uFF0E", "x"]],
    [["projects", "a\u2215b"]],
    [["projects", "\u2024\u2024"]],
  ])("rejects %j", (segments) => {
    expect(validateProxyPath(segments)).toBeNull();
  });
});

describe("csrfOk", () => {
  const own = "http://127.0.0.1:3000";
  const h = (init: Record<string, string>) => new Headers(init);

  it.each([
    ["GET", {}, true],
    ["HEAD", {}, true],
    ["get", { origin: "http://evil.test" }, true],
    ["POST", {}, false],
    ["POST", { "x-cg-csrf": "1" }, true],
    ["POST", { "x-cg-csrf": "0" }, false],
    ["POST", { "x-cg-csrf": "true" }, false],
    ["POST", { "x-cg-csrf": "1", origin: own }, true],
    ["POST", { "x-cg-csrf": "1", origin: "http://evil.test" }, false],
    ["POST", { "x-cg-csrf": "1", origin: "null" }, false],
    ["PUT", { origin: own }, false],
    ["PATCH", { "x-cg-csrf": "1" }, true],
    ["DELETE", { "x-cg-csrf": "1", origin: "http://127.0.0.1:3001" }, false],
    // Next normalizes loopback hosts in req.nextUrl to "localhost"; treat loopback aliases alike.
    ["POST", { "x-cg-csrf": "1", origin: "http://localhost:3000" }, true],
    ["POST", { "x-cg-csrf": "1", origin: "http://[::1]:3000" }, true],
    ["POST", { "x-cg-csrf": "1", origin: "https://127.0.0.1:3000" }, false],
    ["POST", { "x-cg-csrf": "1", origin: "http://localhost.evil.test:3000" }, false],
    ["POST", { "x-cg-csrf": "1", origin: "http://127.0.0.1.evil.test:3000" }, false],
    ["POST", { "x-cg-csrf": "1", origin: "not a url" }, false],
  ] as const)("%s %j -> %s", (method, headers, expected) => {
    expect(csrfOk(method, h(headers), own)).toBe(expected);
  });

  it("requires the Origin host to be allow-listed", () => {
    const headers = h({ "x-cg-csrf": "1", origin: "http://evil.test:3000" });
    // Even if our own origin is the attacker's (DNS rebinding), the Origin host must be allowed.
    expect(csrfOk("POST", headers, "http://evil.test:3000")).toBe(false);
    expect(csrfOk("POST", headers, "http://evil.test:3000", ["evil.test"])).toBe(true);
    const lan = h({ "x-cg-csrf": "1", origin: "http://dash.lan:3000" });
    expect(csrfOk("POST", lan, "http://dash.lan:3000", ["dash.lan"])).toBe(true);
    expect(csrfOk("POST", lan, "http://dash.lan:3000")).toBe(false);
  });

  it("matches a 127.0.0.1 Origin against Next's normalized localhost origin", () => {
    const headers = h({ "x-cg-csrf": "1", origin: "http://127.0.0.1:3000" });
    expect(csrfOk("POST", headers, "http://localhost:3000")).toBe(true);
    expect(csrfOk("POST", headers, "http://localhost:3001")).toBe(false);
  });
});

describe("buildTarget", () => {
  it("joins base, path and search", () => {
    expect(buildTarget("http://127.0.0.1:8000", "projects", "?a=1&b=2")).toBe(
      "http://127.0.0.1:8000/projects?a=1&b=2",
    );
  });

  it("handles an empty search", () => {
    expect(buildTarget("http://127.0.0.1:8000", "inbox", "")).toBe(
      "http://127.0.0.1:8000/inbox",
    );
  });

  it("adds a missing question mark", () => {
    expect(buildTarget("http://b:1", "inbox", "x=1")).toBe("http://b:1/inbox?x=1");
  });

  it("drops a bare question mark", () => {
    expect(buildTarget("http://b:1", "inbox", "?")).toBe("http://b:1/inbox");
  });
});

describe("decodeJwtMaxAge", () => {
  const EIGHT_HOURS = 8 * 3600;
  const now = 1_700_000_000;
  const b64 = (o: unknown) =>
    Buffer.from(JSON.stringify(o)).toString("base64url");
  const tok = (claims: unknown) => `${b64({ alg: "HS256" })}.${b64(claims)}.sig`;

  it("uses exp when sensible", () => {
    expect(decodeJwtMaxAge(tok({ exp: now + 3600, sub: "admin" }), now)).toBe(3600);
  });

  it.each([
    ["garbage", "not-a-jwt"],
    ["bad base64", "a.!!!.c"],
    ["no exp", tok({ sub: "admin" })],
    ["string exp", tok({ exp: "soon" })],
    ["past exp", tok({ exp: now - 10 })],
    ["non-object", `${b64({})}.${b64(42)}.x`],
  ])("falls back to 8h for %s", (_name, token) => {
    expect(decodeJwtMaxAge(token, now)).toBe(EIGHT_HOURS);
  });

  it("caps tokens expiring beyond 7 days at 7 days", () => {
    expect(decodeJwtMaxAge(tok({ exp: now + 30 * 86400 }), now)).toBe(7 * 86400);
    expect(decodeJwtMaxAge(tok({ exp: now + 7 * 86400 }), now)).toBe(7 * 86400);
  });
});

describe("hostAllowed", () => {
  it.each([
    "localhost:3000",
    "localhost",
    "127.0.0.1",
    "127.0.0.1:3000",
    "[::1]:3000",
    "[::1]",
    "LOCALHOST",
    "LocalHost:3000",
  ])("allows %j by default", (host) => {
    expect(hostAllowed(host, DEFAULT_ALLOWED_HOSTS)).toBe(true);
  });

  it.each([
    "evil.test:3000",
    "evil.test",
    "localhost.evil.test",
    "localhost.evil.test:3000",
    "127.0.0.1.evil.test",
    "127.0.0.2",
    "",
    " ",
    "localhost@evil.test",
    "evil.test@localhost",
    "user:pw@localhost:3000",
    "localhost:3000 ",
    " localhost",
    "local host",
    "localhost:abc",
    "localhost:3000:3000",
    "localhost/x",
    "localhost\\x",
    "[::1",
    "::1",
    "localhost.",
  ])("rejects %j", (host) => {
    expect(hostAllowed(host, DEFAULT_ALLOWED_HOSTS)).toBe(false);
  });

  it("rejects a missing header", () => {
    expect(hostAllowed(null, DEFAULT_ALLOWED_HOSTS)).toBe(false);
  });

  it("uses a custom list", () => {
    expect(hostAllowed("dash.lan:3000", ["dash.lan"])).toBe(true);
    expect(hostAllowed("localhost:3000", ["dash.lan"])).toBe(false);
  });
});

describe("allowedHosts", () => {
  it.each([undefined, "", " ", " , ,"])("defaults for %j", (env) => {
    expect(allowedHosts(env)).toEqual(["localhost", "127.0.0.1", "[::1]"]);
  });

  it("parses a comma list, trimmed and lower-cased, ignoring empty entries", () => {
    expect(allowedHosts(" Dash.LAN , ,localhost,")).toEqual(["dash.lan", "localhost"]);
  });
});

describe("proxyTimeoutMs", () => {
  it.each([
    [["projects", UUID, "snapshots", "zip"], "POST"],
    [["projects", UUID, "snapshots", "github"], "post"],
  ])("is 300s for %j", (segs, method) => {
    expect(proxyTimeoutMs(segs.join("/"), method)).toBe(300_000);
  });
  it.each([
    [`projects/${UUID}/snapshots/zip`, "GET"],
    [`projects/${UUID}/snapshots`, "POST"],
    [`projects/${UUID}/scans`, "POST"],
    [`projects/${UUID}/snapshots/zip/x`, "POST"],
    [`scans/${UUID}`, "GET"],
    ["Projects/x/snapshots/zip", "POST"],
    ["projects/x/snapshots/zipx", "POST"],
  ])("is the default for %s %s", (path, method) => {
    expect(proxyTimeoutMs(path, method)).toBe(BACKEND_TIMEOUT_MS);
  });
});

describe("forwardContentLength", () => {
  it.each(["0", "123", "209715200", "123456789012"])("keeps %s", (v) => {
    expect(forwardContentLength(v)).toBe(v);
  });
  it.each([null, "", "-1", "0x10", "1.5", " 12", "12 ", "1234567890123", "1,2", "abc"])("drops %j", (v) => {
    expect(forwardContentLength(v)).toBeNull();
  });
});
