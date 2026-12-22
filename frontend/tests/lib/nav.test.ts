import { describe, expect, it } from "vitest";
import { NAV_ITEMS } from "@/lib/nav";

describe("NAV_ITEMS", () => {
  it("lists Scans right after Projects", () => {
    const hrefs = NAV_ITEMS.map((i) => i.href);
    expect(hrefs.indexOf("/scans")).toBe(hrefs.indexOf("/projects") + 1);
    expect(NAV_ITEMS.find((i) => i.href === "/scans")?.label).toBe("Scans");
  });
});
