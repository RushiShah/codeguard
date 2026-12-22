// @vitest-environment node
/**
 * Live large-upload check through a REAL `next start` server (needs a prior `npm run build`).
 * Why it exists: Next's middleware buffers only 10 MB of a request body unless
 * `experimental.middlewareClientMaxBodySize` is honoured, and Content-Length handling cannot be
 * seen by calling route handlers in-process.
 *
 * Run:  npm run build && LIVE_NEXT=1 npx vitest run tests/live-upload.test.ts   (PowerShell:
 *       $env:LIVE_NEXT=1; npx vitest run tests/live-upload.test.ts)
 */
import { spawn, type ChildProcess } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import http from "node:http";
import net, { type AddressInfo } from "node:net";
import path from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

const LIVE = process.env.LIVE_NEXT === "1";
const PORT = 3101;
const BASE = `http://127.0.0.1:${PORT}`;
const ROOT = path.resolve(__dirname, "..");
const PROJECT_ID = "33333333-3333-4333-8333-333333333333";
const SIZE = 12 * 1024 * 1024;

/** True when something already accepts connections on 127.0.0.1:port. */
function portInUse(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const sock = net.connect({ host: "127.0.0.1", port });
    sock.once("connect", () => {
      sock.destroy();
      resolve(true);
    });
    sock.once("error", () => resolve(false));
  });
}

function b64url(o: unknown): string {
  return Buffer.from(JSON.stringify(o)).toString("base64url");
}
const TOKEN = `${b64url({ alg: "HS256", typ: "JWT" })}.${b64url({ sub: "admin", exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;

type Got = { authorization?: string; contentLength?: string; transferEncoding?: string; bytes: number; sha256: string; url: string };

describe.skipIf(!LIVE)(
  LIVE ? "live 12 MB upload through next start" : "live 12 MB upload (SKIPPED: set LIVE_NEXT=1 after `npm run build` to run)",
  () => {
    let backend: http.Server;
    let child: ChildProcess | undefined;
    let childOut = "";
    const got: Got[] = [];

    beforeAll(async () => {
      if (!existsSync(path.join(ROOT, ".next", "BUILD_ID"))) {
        throw new Error("No production build found: run `npm run build` in frontend/ first (.next/BUILD_ID is missing).");
      }
      if (await portInUse(PORT)) {
        throw new Error(`Port ${PORT} on 127.0.0.1 is already in use: stop whatever listens there (this test starts its own next server) and retry.`);
      }
      backend = http.createServer((req, res) => {
        const hash = createHash("sha256");
        let bytes = 0;
        req.on("data", (c: Buffer) => {
          hash.update(c);
          bytes += c.length;
        });
        req.on("end", () => {
          res.setHeader("content-type", "application/json");
          if (req.url === "/auth/login") return res.end(JSON.stringify({ token: TOKEN }));
          got.push({
            authorization: req.headers.authorization,
            contentLength: req.headers["content-length"],
            transferEncoding: req.headers["transfer-encoding"],
            bytes,
            sha256: hash.digest("hex"),
            url: req.url ?? "",
          });
          res.statusCode = 201;
          res.end(JSON.stringify({ id: "snap-live" }));
        });
      });
      await new Promise<void>((r) => backend.listen(0, "127.0.0.1", r));
      const backendPort = (backend.address() as AddressInfo).port;

      child = spawn(
        process.execPath,
        [path.join(ROOT, "node_modules", "next", "dist", "bin", "next"), "start", "-H", "127.0.0.1", "-p", String(PORT)],
        {
          cwd: ROOT,
          env: { ...process.env, BACKEND_URL: `http://127.0.0.1:${backendPort}`, NODE_ENV: "production" },
          stdio: ["ignore", "pipe", "pipe"],
        },
      );
      child.stdout?.on("data", (d: Buffer) => (childOut += d.toString()));
      child.stderr?.on("data", (d: Buffer) => (childOut += d.toString()));
      let exited = false;
      child.on("exit", () => (exited = true));

      const deadline = Date.now() + 60_000;
      for (;;) {
        if (exited) throw new Error(`next start exited early:\n${childOut}`);
        try {
          const r = await fetch(`${BASE}/login`);
          if (r.status < 500) break;
        } catch {
          /* not up yet */
        }
        if (Date.now() > deadline) throw new Error(`next start not ready in 60 s:\n${childOut}`);
        await new Promise((r) => setTimeout(r, 300));
      }
    }, 90_000);

    afterAll(async () => {
      if (child && child.pid !== undefined && child.exitCode === null) {
        const done = new Promise<void>((r) => child!.once("exit", () => r()));
        let killed = false;
        if (process.platform === "win32") {
          killed = await new Promise<boolean>((r) => {
            const k = spawn("taskkill", ["/pid", String(child!.pid), "/T", "/F"]);
            k.once("error", () => r(false));
            k.once("exit", (code) => r(code === 0));
          });
        }
        if (!killed) child.kill();
        await Promise.race([done, new Promise((r) => setTimeout(r, 10_000))]);
      }
      await new Promise<void>((r) => (backend ? backend.close(() => r()) : r()));
    }, 30_000);

    it("a 12 MB multipart ZIP upload reaches the backend intact, with a plain content-length", async () => {
      const login = await fetch(`${BASE}/api/auth/login`, {
        method: "POST",
        headers: { "content-type": "application/json", "x-cg-csrf": "1" },
        body: JSON.stringify({ password: "any" }),
      });
      expect(login.status).toBe(200);
      const cookie = (login.headers.get("set-cookie") ?? "").split(";")[0];
      expect(cookie).toContain("cg_token=");

      // Deterministic pseudo-random bytes (xorshift32).
      const data = new Uint8Array(SIZE);
      let x = 0x9e3779b9;
      for (let i = 0; i < SIZE; i++) {
        x ^= x << 13;
        x ^= x >>> 17;
        x ^= x << 5;
        data[i] = x & 0xff;
      }
      const form = new FormData();
      form.append("file", new Blob([data], { type: "application/zip" }), "big.zip");
      const probe = new Response(form); // serialises the multipart exactly once
      const contentType = probe.headers.get("content-type") ?? "";
      const payload = Buffer.from(await probe.arrayBuffer());
      const expectedSha = createHash("sha256").update(payload).digest("hex");
      expect(payload.length).toBeGreaterThan(SIZE);

      const res = await fetch(`${BASE}/api/backend/projects/${PROJECT_ID}/snapshots/zip`, {
        method: "POST",
        headers: { cookie, "x-cg-csrf": "1", "content-type": contentType },
        body: payload,
      });
      expect(res.status, childOut).toBe(201);

      expect(got).toHaveLength(1);
      const g = got[0];
      expect(g.url).toBe(`/projects/${PROJECT_ID}/snapshots/zip`);
      expect(g.bytes).toBe(payload.length);
      expect(g.sha256).toBe(expectedSha);
      expect(g.contentLength).toBe(String(payload.length));
      expect(g.contentLength).toMatch(/^\d+$/);
      expect(g.transferEncoding).toBeUndefined();
      expect(g.authorization).toBe(`Bearer ${TOKEN}`);
    }, 120_000);
  },
);
