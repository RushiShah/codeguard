import type {
  Analysis,
  ChangedFile,
  Draft,
  FindingsPage,
  InboxItem,
  PackRecommendation,
  PackSummary,
  PostedStatus,
  Preview,
  Project,
  PullDetail,
  PullSummary,
  QueuedResult,
  Review,
  Rule,
  Scan,
  ScanDetail,
  ScanFinding,
  ScanFindingsPage,
  ScanListItem,
  Snapshot,
  ToolRun,
} from "./types";

export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

const PREFIX = "/api/backend";
const FAILED = "Request failed";
const UUID_RE = /^[0-9a-f-]{36}$/i;
const SLUG_RE = /^[A-Za-z0-9._~-]+$/;

let redirecting = false;

export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { "x-cg-csrf": "1" };
  const init: RequestInit = { method, headers, credentials: "same-origin" };
  if (body !== undefined) {
    headers["content-type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  return send<T>(path, init);
}

async function send<T>(path: string, init: RequestInit): Promise<T> {
  const res = await fetch(`${PREFIX}${path}`, init);
  if (res.status === 401) {
    if (!redirecting) {
      redirecting = true;
      window.location.assign("/login");
    }
    throw new ApiError(401, "Not signed in");
  }
  if (!res.ok) {
    let detail = FAILED;
    try {
      const data: unknown = await res.json();
      const d = (data as { detail?: unknown } | null)?.detail;
      if (typeof d === "string") detail = d;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

function id(value: string): string {
  if (typeof value !== "string" || !UUID_RE.test(value)) throw new ApiError(400, "Invalid id");
  return value;
}

function slug(value: string): string {
  if (typeof value !== "string" || !SLUG_RE.test(value) || value === "." || value === "..") {
    throw new ApiError(400, "Invalid id");
  }
  return value;
}

type Param = string | number | boolean | undefined;

function qs(params: [string, Param][]): string {
  const parts = params
    .filter(([, v]) => v !== undefined)
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

export interface FindingsQuery {
  inDiff?: "true" | "false" | "all";
  severity?: string;
  tool?: string;
  source?: string;
  limit?: number;
  offset?: number;
}

export interface RulesQuery {
  projectId?: string;
  include?: "all" | "effective";
  status?: "active" | "suggested" | "rejected";
  kind?: "executable" | "guidance";
}

export interface ProjectCreate {
  name: string;
  source_type: "github" | "zip";
  github_repo?: string | null;
  privacy_mode?: "full_ai" | "tools_only";
}

export interface ScanFindingsQuery {
  severity?: string;
  source?: string;
  tool?: string;
  q?: string;
  includeFalsePositives?: boolean;
  limit?: number;
  offset?: number;
}

/** Same upper bound as the backend's ZIP limit; checked locally to avoid a doomed upload. */
export const MAX_ZIP_BYTES = 200 * 1024 * 1024;

async function uploadZip(projectId: string, file: File): Promise<Snapshot> {
  const pid = id(projectId);
  if (file.size > MAX_ZIP_BYTES) throw new ApiError(413, "Archive is too large (200 MB max)");
  const form = new FormData();
  form.append("file", file);
  // No content-type header: the browser adds the multipart boundary.
  return send<Snapshot>(`/projects/${pid}/snapshots/zip`, {
    method: "POST",
    headers: { "x-cg-csrf": "1" },
    credentials: "same-origin",
    body: form,
  });
}

type Body = Record<string, unknown>;

const endpoints = {
  inbox: () => request<InboxItem[]>("GET", "/inbox"),

  projects: () => request<Project[]>("GET", "/projects"),
  createProject: (body: ProjectCreate) => request<Project>("POST", "/projects", body),
  setReviewEnabled: (projectId: string, enabled: boolean) =>
    request<Project>("PATCH", `/projects/${id(projectId)}`, { review_enabled: enabled }),
  poll: (projectId: string) => request<QueuedResult>("POST", `/projects/${id(projectId)}/poll`),
  pulls: (projectId: string) => request<PullSummary[]>("GET", `/projects/${id(projectId)}/pulls`),

  pull: (pullId: string) => request<PullDetail>("GET", `/pulls/${id(pullId)}`),
  files: (revId: string, includePatch?: boolean) =>
    request<ChangedFile[]>(
      "GET",
      `/revisions/${id(revId)}/files${qs([["include_patch", includePatch ? true : undefined]])}`,
    ),
  analysis: (revId: string) => request<Analysis>("GET", `/revisions/${id(revId)}/analysis`),
  findings: (revId: string, q: FindingsQuery = {}) =>
    request<FindingsPage>(
      "GET",
      `/revisions/${id(revId)}/findings${qs([
        ["in_diff", q.inDiff],
        ["severity", q.severity],
        ["tool", q.tool],
        ["source", q.source],
        ["limit", q.limit],
        ["offset", q.offset],
      ])}`,
    ),
  review: (revId: string) => request<Review>("GET", `/revisions/${id(revId)}/review`),
  toolRuns: (revId: string) => request<ToolRun[]>("GET", `/revisions/${id(revId)}/tool-runs`),
  draft: (revId: string) => request<Draft>("GET", `/revisions/${id(revId)}/review/draft`),
  saveDraft: (revId: string, body: { body: string }) =>
    request<Draft>("PUT", `/revisions/${id(revId)}/review/draft`, body),
  preview: (revId: string, inlineIds?: string[]) =>
    request<Preview>(
      "GET",
      `/revisions/${id(revId)}/review/preview${qs((inlineIds ?? []).map((i): [string, Param] => ["inline", id(i)]))}`,
    ),
  approve: (revId: string, body: { preview_hash: string; inline_finding_ids: string[] }) =>
    request<QueuedResult>("POST", `/revisions/${id(revId)}/review/post`, body),
  posted: (revId: string) => request<PostedStatus>("GET", `/revisions/${id(revId)}/review/posted`),

  snapshots: (projectId: string) => request<Snapshot[]>("GET", `/projects/${id(projectId)}/snapshots`),
  uploadZip,
  snapshotFromGithub: (projectId: string, ref?: string) =>
    request<Snapshot>("POST", `/projects/${id(projectId)}/snapshots/github`, ref === undefined ? {} : { ref }),
  createScan: (projectId: string, snapshotId?: string) =>
    request<Scan>(
      "POST",
      `/projects/${id(projectId)}/scans`,
      snapshotId === undefined ? {} : { snapshot_id: id(snapshotId) },
    ),
  scans: () => request<ScanListItem[]>("GET", "/scans"),
  projectScans: (projectId: string) => request<ScanListItem[]>("GET", `/projects/${id(projectId)}/scans`),
  scan: (scanId: string) => request<ScanDetail>("GET", `/scans/${id(scanId)}`),
  scanTop: (scanId: string, limit?: number) =>
    request<ScanFinding[]>("GET", `/scans/${id(scanId)}/top${qs([["limit", limit]])}`),
  scanFindings: (scanId: string, q: ScanFindingsQuery = {}) =>
    request<ScanFindingsPage>(
      "GET",
      `/scans/${id(scanId)}/findings${qs([
        ["severity", q.severity],
        ["source", q.source],
        ["tool", q.tool],
        ["q", q.q],
        ["include_false_positives", q.includeFalsePositives ? true : undefined],
        ["limit", q.limit],
        ["offset", q.offset],
      ])}`,
    ),

  packs: () => request<PackSummary[]>("GET", "/standards/packs"),
  adoptPack: (packId: string) =>
    request<{ created: number; skipped: number }>("POST", `/standards/packs/${slug(packId)}/adopt`),
  rules: (q: RulesQuery = {}) =>
    request<Rule[]>(
      "GET",
      `/standards${qs([
        ["project_id", q.projectId === undefined ? undefined : id(q.projectId)],
        ["include", q.include],
        ["status", q.status],
        ["kind", q.kind],
      ])}`,
    ),
  createRule: (body: Body) => request<Rule>("POST", "/standards", body),
  updateRule: (ruleId: string, body: Body) => request<Rule>("PUT", `/standards/${id(ruleId)}`, body),
  patchRule: (ruleId: string, body: { enabled?: boolean; severity?: string }) =>
    request<Rule>("PATCH", `/standards/${id(ruleId)}`, body),
  deleteRule: (ruleId: string) => request<void>("DELETE", `/standards/${id(ruleId)}`),
  validateRule: (body: Body) =>
    request<{ ok: boolean; canonical_yaml: string | null }>("POST", "/standards/validate", body),
  acceptRule: (ruleId: string) => request<Rule>("POST", `/standards/${id(ruleId)}/accept`),
  rejectRule: (ruleId: string) => request<Rule>("POST", `/standards/${id(ruleId)}/reject`),
  override: (projectId: string, body: { key: string; enabled?: boolean; severity?: string }) =>
    request<Rule>("POST", `/projects/${id(projectId)}/standards/override`, body),
  recommendations: (projectId: string) =>
    request<PackRecommendation[]>("GET", `/projects/${id(projectId)}/standards/recommendations`),
  suggest: (projectId: string) =>
    request<QueuedResult>("POST", `/projects/${id(projectId)}/standards/suggest`),
};

/** Same-origin download URL (not fetched here); throws synchronously on a bad id. */
function scanExportUrl(scanId: string): string {
  return `${PREFIX}/scans/${id(scanId)}/export.md`;
}

type Endpoints = typeof endpoints & { scanExportUrl: typeof scanExportUrl };

// Id validation throws synchronously; surface it as a rejected promise instead.
function rejecting<F extends (...args: never[]) => Promise<unknown>>(fn: F): F {
  return ((...args: Parameters<F>) => {
    try {
      return fn(...args);
    } catch (e) {
      return Promise.reject(e);
    }
  }) as F;
}

export const api: Endpoints = {
  ...(Object.fromEntries(Object.entries(endpoints).map(([k, fn]) => [k, rejecting(fn)])) as typeof endpoints),
  scanExportUrl,
};
