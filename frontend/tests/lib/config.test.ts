import { afterEach, describe, expect, it } from "vitest";
import { COOKIE_NAME, backendUrl } from "@/lib/config";

const original = process.env.BACKEND_URL;

afterEach(() => {
  if (original === undefined) delete process.env.BACKEND_URL;
  else process.env.BACKEND_URL = original;
});

describe("config", () => {
  it("exposes the cookie name", () => {
    expect(COOKIE_NAME).toBe("cg_token");
  });

  it("defaults to the local backend", () => {
    delete process.env.BACKEND_URL;
    expect(backendUrl()).toBe("http://127.0.0.1:8000");
  });

  it("strips trailing slashes", () => {
    process.env.BACKEND_URL = "http://example.test:9000//";
    expect(backendUrl()).toBe("http://example.test:9000");
  });

  it("honours the env var", () => {
    process.env.BACKEND_URL = "http://backend:8001";
    expect(backendUrl()).toBe("http://backend:8001");
  });
});
