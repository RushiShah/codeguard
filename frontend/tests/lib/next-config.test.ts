// @vitest-environment node
import { describe, expect, it } from "vitest";
import nextConfig from "../../next.config";

describe("next.config", () => {
  it("sets anti-framing and referrer headers on every path", async () => {
    const rules = await nextConfig.headers!();
    const rule = rules.find((r) => r.source === "/:path*")!;
    const h = Object.fromEntries(rule.headers.map((x) => [x.key, x.value]));
    expect(h["X-Frame-Options"]).toBe("DENY");
    expect(h["Content-Security-Policy"]).toBe("frame-ancestors 'none'");
    expect(h["Referrer-Policy"]).toBe("no-referrer");
  });

  it("disables the image optimizer so it cannot bypass the Host check", () => {
    expect(nextConfig.images?.unoptimized).toBe(true);
  });

  it("buffers request bodies for middleware past the 200 MB zip limit", () => {
    const limit = nextConfig.experimental?.middlewareClientMaxBodySize;
    expect(limit).toBe("210mb");
  });
});
