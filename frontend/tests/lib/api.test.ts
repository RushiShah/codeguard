import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ID = "123e4567-e89b-12d3-a456-426614174000";
const ID2 = "223e4567-e89b-12d3-a456-426614174001";

let assign: ReturnType<typeof vi.fn>;
let fetchMock: ReturnType<typeof vi.fn>;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

async function load() {
  vi.resetModules();
  return await import("@/lib/api");
}

beforeEach(() => {
  assign = vi.fn();
  Object.defineProperty(window, "location", { value: { assign }, writable: true, configurable: true });
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("request", () => {
  it("sends the CSRF header, same-origin credentials and parses JSON", async () => {
    const { request } = await load();
    fetchMock.mockResolvedValue(json({ a: 1 }));
    await expect(request("GET", "/inbox")).resolves.toEqual({ a: 1 });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/backend/inbox");
    expect(init.method).toBe("GET");
    expect(init.credentials).toBe("same-origin");
    expect(new Headers(init.headers).get("x-cg-csrf")).toBe("1");
  });

  it("sends JSON bodies with a content type", async () => {
    const { request } = await load();
    fetchMock.mockResolvedValue(json({ ok: true }));
    await request("POST", "/projects", { name: "x" });
    const [, init] = fetchMock.mock.calls[0];
    expect(init.body).toBe('{"name":"x"}');
    expect(new Headers(init.headers).get("content-type")).toBe("application/json");
  });

  it("maps a string detail to ApiError", async () => {
    const { request, ApiError } = await load();
    fetchMock.mockResolvedValue(json({ detail: "nope" }, 404));
    const err = (await request("GET", "/x").catch((e: unknown) => e)) as { status: number; detail: string };
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(404);
    expect(err.detail).toBe("nope");
  });

  it("uses a fixed message for non-string detail", async () => {
    const { request } = await load();
    fetchMock.mockResolvedValue(json({ detail: [{ msg: "bad" }] }, 422));
    const err = (await request("GET", "/x").catch((e: unknown) => e)) as { status: number; detail: string };
    expect(err.status).toBe(422);
    expect(err.detail).toBe("Request failed");
  });

  it("uses a fixed message when the error body is not JSON", async () => {
    const { request } = await load();
    fetchMock.mockResolvedValue(new Response("<html>", { status: 502 }));
    const err = (await request("GET", "/x").catch((e: unknown) => e)) as { status: number; detail: string };
    expect(err.detail).toBe("Request failed");
  });

  it("redirects to /login once on 401 and throws", async () => {
    const { request } = await load();
    fetchMock.mockImplementation(async () => json({ detail: "x" }, 401));
    await expect(request("GET", "/a")).rejects.toMatchObject({ status: 401 });
    await expect(request("GET", "/b")).rejects.toMatchObject({ status: 401 });
    expect(assign).toHaveBeenCalledTimes(1);
    expect(assign).toHaveBeenCalledWith("/login");
  });

  it("returns undefined for 204", async () => {
    const { request } = await load();
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await expect(request("DELETE", "/standards/" + ID)).resolves.toBeUndefined();
  });
});

describe("api", () => {
  beforeEach(() => fetchMock.mockImplementation(async () => json({})));
  const last = () => fetchMock.mock.calls.at(-1)!;

  it("builds the findings query string", async () => {
    const { api } = await load();
    await api.findings(ID, { inDiff: "all", severity: "high", limit: 50 });
    expect(last()[0]).toBe(`/api/backend/revisions/${ID}/findings?in_diff=all&severity=high&limit=50`);
  });

  it("encodes query values and skips undefined", async () => {
    const { api } = await load();
    await api.findings(ID, { tool: "a b&c", source: "ai_suspected", offset: 0 });
    expect(last()[0]).toBe(
      `/api/backend/revisions/${ID}/findings?tool=a%20b%26c&source=ai_suspected&offset=0`,
    );
    await api.findings(ID);
    expect(last()[0]).toBe(`/api/backend/revisions/${ID}/findings`);
  });

  it("builds the rules query", async () => {
    const { api } = await load();
    await api.rules({ projectId: ID, include: "effective", status: "active", kind: "guidance" });
    expect(last()[0]).toBe(
      `/api/backend/standards?project_id=${ID}&include=effective&status=active&kind=guidance`,
    );
  });

  it("maps endpoints to method and path", async () => {
    const { api } = await load();
    const cases: [() => Promise<unknown>, string, string][] = [
      [() => api.inbox(), "GET", "/inbox"],
      [() => api.projects(), "GET", "/projects"],
      [() => api.createProject({ name: "n", source_type: "zip" }), "POST", "/projects"],
      [() => api.setReviewEnabled(ID, true), "PATCH", `/projects/${ID}`],
      [() => api.poll(ID), "POST", `/projects/${ID}/poll`],
      [() => api.pulls(ID), "GET", `/projects/${ID}/pulls`],
      [() => api.pull(ID), "GET", `/pulls/${ID}`],
      [() => api.files(ID), "GET", `/revisions/${ID}/files`],
      [() => api.files(ID, true), "GET", `/revisions/${ID}/files?include_patch=true`],
      [() => api.analysis(ID), "GET", `/revisions/${ID}/analysis`],
      [() => api.review(ID), "GET", `/revisions/${ID}/review`],
      [() => api.toolRuns(ID), "GET", `/revisions/${ID}/tool-runs`],
      [() => api.draft(ID), "GET", `/revisions/${ID}/review/draft`],
      [() => api.saveDraft(ID, { body: "b" }), "PUT", `/revisions/${ID}/review/draft`],
      [() => api.preview(ID), "GET", `/revisions/${ID}/review/preview`],
      [() => api.preview(ID, [ID, ID2]), "GET", `/revisions/${ID}/review/preview?inline=${ID}&inline=${ID2}`],
      [() => api.approve(ID, { preview_hash: "h", inline_finding_ids: [] }), "POST", `/revisions/${ID}/review/post`],
      [() => api.posted(ID), "GET", `/revisions/${ID}/review/posted`],
      [() => api.packs(), "GET", "/standards/packs"],
      [() => api.adoptPack("python-core"), "POST", "/standards/packs/python-core/adopt"],
      [() => api.createRule({}), "POST", "/standards"],
      [() => api.updateRule(ID, {}), "PUT", `/standards/${ID}`],
      [() => api.patchRule(ID, { enabled: false }), "PATCH", `/standards/${ID}`],
      [() => api.deleteRule(ID), "DELETE", `/standards/${ID}`],
      [() => api.validateRule({ kind: "guidance" }), "POST", "/standards/validate"],
      [() => api.acceptRule(ID), "POST", `/standards/${ID}/accept`],
      [() => api.rejectRule(ID), "POST", `/standards/${ID}/reject`],
      [() => api.override(ID, { key: "k", enabled: true }), "POST", `/projects/${ID}/standards/override`],
      [() => api.recommendations(ID), "GET", `/projects/${ID}/standards/recommendations`],
      [() => api.suggest(ID), "POST", `/projects/${ID}/standards/suggest`],
    ];
    for (const [call, method, path] of cases) {
      await call();
      const [url, init] = last();
      expect([init.method, url]).toEqual([method, `/api/backend${path}`]);
    }
  });

  it("rejects non-UUID ids before fetching", async () => {
    const { api, ApiError } = await load();
    for (const bad of ["../x", "abc", ID + "/x", "g".repeat(36)]) {
      const err = (await api.pull(bad).catch((e: unknown) => e)) as { status: number; detail: string };
      expect(err).toBeInstanceOf(ApiError);
      expect(err.status).toBe(400);
      expect(err.detail).toBe("Invalid id");
    }
    await expect(api.findings("nope")).rejects.toMatchObject({ status: 400 });
    await expect(api.preview(ID, ["bad"])).rejects.toMatchObject({ status: 400 });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects unsafe pack ids before fetching", async () => {
    const { api } = await load();
    await expect(api.adoptPack("../x")).rejects.toMatchObject({ status: 400 });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("scan and snapshot api", () => {
  it("snapshots / scans / projectScans / scan / scanTop / scanFindings hit the right urls", async () => {
    const { api } = await load();
    fetchMock.mockImplementation(async () => json([]));
    await api.snapshots(ID);
    await api.scans();
    await api.projectScans(ID);
    await api.scan(ID);
    await api.scanTop(ID, 5);
    await api.scanTop(ID);
    await api.scanFindings(ID, { severity: "high", source: "tool_confirmed", tool: "ai", q: "a b", includeFalsePositives: true, limit: 20, offset: 40 });
    await api.scanFindings(ID, {});
    const urls = fetchMock.mock.calls.map((c) => c[0]);
    expect(urls).toEqual([
      `/api/backend/projects/${ID}/snapshots`,
      "/api/backend/scans",
      `/api/backend/projects/${ID}/scans`,
      `/api/backend/scans/${ID}`,
      `/api/backend/scans/${ID}/top?limit=5`,
      `/api/backend/scans/${ID}/top`,
      `/api/backend/scans/${ID}/findings?severity=high&source=tool_confirmed&tool=ai&q=a%20b&include_false_positives=true&limit=20&offset=40`,
      `/api/backend/scans/${ID}/findings`,
    ]);
  });

  it("createScan posts snapshot_id or an empty object", async () => {
    const { api } = await load();
    fetchMock.mockImplementation(async () => json({ id: ID2 }, 201));
    await api.createScan(ID, ID2);
    await api.createScan(ID);
    expect(fetchMock.mock.calls[0][0]).toBe(`/api/backend/projects/${ID}/scans`);
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    expect(fetchMock.mock.calls[0][1].body).toBe(JSON.stringify({ snapshot_id: ID2 }));
    expect(fetchMock.mock.calls[1][1].body).toBe("{}");
  });

  it("snapshotFromGithub posts the ref or an empty object", async () => {
    const { api } = await load();
    fetchMock.mockImplementation(async () => json({ id: ID2 }, 201));
    await api.snapshotFromGithub(ID, "main");
    await api.snapshotFromGithub(ID);
    expect(fetchMock.mock.calls[0][0]).toBe(`/api/backend/projects/${ID}/snapshots/github`);
    expect(fetchMock.mock.calls[0][1].body).toBe('{"ref":"main"}');
    expect(fetchMock.mock.calls[1][1].body).toBe("{}");
  });

  it("rejects malformed ids without fetching", async () => {
    const { api, ApiError } = await load();
    const bad = "../x";
    const calls = [
      api.snapshots(bad), api.uploadZip(bad, new File(["x"], "a.zip")), api.snapshotFromGithub(bad),
      api.createScan(bad), api.createScan(ID, bad), api.projectScans(bad), api.scan(bad),
      api.scanTop(bad), api.scanFindings(bad, {}),
    ];
    for (const c of calls) await expect(c).rejects.toBeInstanceOf(ApiError);
    expect(() => api.scanExportUrl(bad)).toThrow(ApiError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("scanExportUrl is a same-origin path", async () => {
    const { api } = await load();
    expect(api.scanExportUrl(ID)).toBe(`/api/backend/scans/${ID}/export.md`);
  });
});

describe("uploadZip", () => {
  it("sends multipart field file with CSRF and no content-type", async () => {
    const { api } = await load();
    fetchMock.mockResolvedValue(json({ id: ID2 }, 201));
    const file = new File(["zipdata"], "repo.zip", { type: "application/zip" });
    await api.uploadZip(ID, file);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`/api/backend/projects/${ID}/snapshots/zip`);
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("same-origin");
    const h = new Headers(init.headers);
    expect(h.get("x-cg-csrf")).toBe("1");
    expect(h.has("content-type")).toBe(false);
    expect(init.body).toBeInstanceOf(FormData);
    expect((init.body as FormData).get("file")).toBeInstanceOf(File);
    expect(((init.body as FormData).get("file") as File).name).toBe("repo.zip");
  });

  it("sends a file of exactly 200 MB", async () => {
    const { api } = await load();
    fetchMock.mockResolvedValue(json({ id: ID2 }, 201));
    const edge = new File(["x"], "a.zip");
    Object.defineProperty(edge, "size", { value: 200 * 1024 * 1024 });
    await api.uploadZip(ID, edge);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("rejects files over 200 MB locally", async () => {
    const { api } = await load();
    const big = { size: 200 * 1024 * 1024 + 1, name: "a.zip" } as File;
    const err = (await api.uploadZip(ID, big).catch((e: unknown) => e)) as { status: number; detail: string };
    expect(err.status).toBe(413);
    expect(err.detail).toBe("Archive is too large (200 MB max)");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([413, 422])("throws ApiError with backend detail on %i", async (status) => {
    const { api } = await load();
    fetchMock.mockResolvedValue(json({ detail: "bad archive" }, status));
    const err = (await api.uploadZip(ID, new File(["x"], "a.zip")).catch((e: unknown) => e)) as { status: number; detail: string };
    expect(err.status).toBe(status);
    expect(err.detail).toBe("bad archive");
  });

  it("redirects to /login on 401", async () => {
    const { api } = await load();
    fetchMock.mockResolvedValue(json({ detail: "x" }, 401));
    await expect(api.uploadZip(ID, new File(["x"], "a.zip"))).rejects.toMatchObject({ status: 401 });
    expect(assign).toHaveBeenCalledWith("/login");
  });
});
