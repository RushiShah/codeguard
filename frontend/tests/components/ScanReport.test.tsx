import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: {
      scan: vi.fn(), scanTop: vi.fn(), scanFindings: vi.fn(),
      scanExportUrl: (id: string) => `/api/backend/scans/${id}/export.md`,
    },
  };
});
const params = vi.hoisted(() => ({ value: { scanId: "" } as { scanId?: unknown } }));
vi.mock("next/navigation", () => ({ useParams: () => params.value }));

import ScanPage from "@/app/scans/[scanId]/page";
import { ScanReport } from "@/components/ScanReport";
import { ApiError, api } from "@/lib/api";
import type { ScanDetail, ScanFinding } from "@/lib/types";

const S = "55555555-5555-5555-5555-555555555555";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;
const X = "<img src=x onerror=alert(1)>";

function scan(o: Partial<ScanDetail> = {}): ScanDetail {
  return {
    id: S, project_id: "p", snapshot_id: "s", status: "ready", error: null, started_at: null, finished_at: null,
    created_at: "2026-12-22T10:00:00Z", ai_status: "done", ai_error: null, ai_model: "claude-x", ai_summary: "Looks risky.",
    input_tokens: 0, output_tokens: 0, project_name: "Proj", privacy_mode: "full_ai", snapshot_ref: "main@abc",
    stack: { languages: ["python"] }, gaps: [], tool_runs: [], likely_false_positive: 0, hotspots: [],
    counts: { by_severity: { high: 2 }, by_source: { tool_confirmed: 2 }, by_tool: { semgrep: 2 } }, ...o,
  };
}
function finding(o: Partial<ScanFinding> = {}): ScanFinding {
  return {
    id: "t1", tool: "semgrep", rule_id: "r", severity: "high", confidence: "high", source: "tool_confirmed",
    title: "Top one", description: "", path: "a.py", start_line: 1, end_line: 2, snippet: "x", why: "", suggested_fix: null,
    triage: null, triage_note: null, hotspot_rank: 1, ...o,
  };
}
const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(0); });

describe("ScanReport", () => {
  beforeEach(() => {
    Object.values(api).forEach((f) => typeof f === "function" && "mockReset" in f && m(f).mockReset());
    m(api.scanTop).mockResolvedValue([finding()]);
    m(api.scanFindings).mockResolvedValue({ items: [], total: 0 });
  });
  afterEach(() => vi.useRealTimers());

  it("renders the header, summary label, counts and top findings", async () => {
    m(api.scan).mockResolvedValue(scan());
    render(<ScanReport scanId={S} />);
    expect(await screen.findByText("Proj")).toBeInTheDocument();
    expect(screen.getByText("main@abc")).toBeInTheDocument();
    expect(screen.getByText("full_ai")).toBeInTheDocument();
    expect(screen.getByText("AI-generated, untrusted")).toBeInTheDocument();
    expect(screen.getByText("Looks risky.")).toBeInTheDocument();
    expect(screen.getByText(/claude-x/)).toBeInTheDocument();
    expect(await screen.findByText("Top one")).toBeInTheDocument();
    expect(api.scanTop).toHaveBeenCalledWith(S, 20);
    const names = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(names).toEqual(["AI summary", "Counts", "Scan gaps", "Tool runs", "Top findings", "All findings"]);
  });

  it.each([
    ["skipped_privacy", "Tools only: no code was sent to an AI provider"],
    ["disabled", "AI review is not configured"],
    ["budget_exceeded", "The monthly AI token cap was reached"],
    ["unavailable", "The AI provider was not available"],
    ["failed", "The AI review failed"],
  ])("explains AI status %s", async (status, text) => {
    m(api.scan).mockResolvedValue(scan({ ai_status: status, ai_model: null, ai_summary: null }));
    render(<ScanReport scanId={S} />);
    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
  });

  it("explains an unavailable AI review caused by an incomplete secret scan", async () => {
    m(api.scan).mockResolvedValue(
      scan({ ai_status: "unavailable", ai_error: "secret_scan_incomplete", ai_model: null, ai_summary: null }),
    );
    render(<ScanReport scanId={S} />);
    expect(
      await screen.findByText("The AI review was skipped because the secret scan did not complete"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/provider was not available/)).not.toBeInTheDocument();
  });

  it("shows ai_error text with a failed AI review, and no explanation when done", async () => {
    m(api.scan).mockResolvedValue(scan({ ai_status: "failed", ai_error: X }));
    const { container } = render(<ScanReport scanId={S} />);
    expect(await screen.findByText(new RegExp(X.replace(/[()]/g, "\\$&")))).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });

  it("shows 'pending' only while the scan is not final", async () => {
    m(api.scan).mockResolvedValue(scan({ status: "ready", ai_status: "pending" }));
    const { unmount } = render(<ScanReport scanId={S} />);
    await screen.findByText("Proj");
    expect(screen.queryByText(/AI review: pending/)).not.toBeInTheDocument();
    unmount();
    m(api.scan).mockResolvedValue(scan({ status: "running", ai_status: "pending" }));
    render(<ScanReport scanId={S} />);
    expect(await screen.findByText(/AI review: pending/)).toBeInTheDocument();
  });

  it("running scan shows progress, no findings requests, polls until final, then stops", async () => {
    vi.useFakeTimers();
    m(api.scan).mockResolvedValueOnce(scan({ status: "running" })).mockResolvedValue(scan({ status: "ready" }));
    render(<ScanReport scanId={S} />);
    await flush();
    expect(screen.getByText(/Scan in progress/)).toBeInTheDocument();
    expect(api.scanTop).not.toHaveBeenCalled();
    expect(api.scanFindings).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.scan).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Scan in progress/)).not.toBeInTheDocument();
    expect(api.scanTop).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(api.scan).toHaveBeenCalledTimes(2);
  });

  it("stops after 120 polls with a 'taking longer than expected' note, and on unmount", async () => {
    vi.useFakeTimers();
    m(api.scan).mockResolvedValue(scan({ status: "queued" }));
    const { unmount } = render(<ScanReport scanId={S} />);
    await flush();
    for (let i = 0; i < 130; i++) await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.scan).toHaveBeenCalledTimes(121);
    expect(screen.getByText(/taking longer than expected/)).toBeInTheDocument();
    expect(api.scanFindings).not.toHaveBeenCalled();
    unmount();
  });

  it("stops polling on unmount", async () => {
    vi.useFakeTimers();
    m(api.scan).mockResolvedValue(scan({ status: "running" }));
    const { unmount } = render(<ScanReport scanId={S} />);
    await flush();
    unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(api.scan).toHaveBeenCalledTimes(1);
  });

  it("failed scan shows its error and no findings sections or requests", async () => {
    m(api.scan).mockResolvedValue(scan({ status: "failed", error: `boom ${X}` }));
    const { container } = render(<ScanReport scanId={S} />);
    expect(await screen.findByText(`boom ${X}`)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.queryByText("Top findings")).not.toBeInTheDocument();
    expect(screen.queryByText("All findings")).not.toBeInTheDocument();
    expect(api.scanTop).not.toHaveBeenCalled();
    expect(api.scanFindings).not.toHaveBeenCalled();
  });

  it("lists gaps, with 'No gaps recorded' only for a ready scan without gaps", async () => {
    m(api.scan).mockResolvedValue(
      scan({ gaps: [{ kind: "tool_not_run", count: 1, detail: "semgrep missing", examples: ["x.py"] }] }),
    );
    const { unmount } = render(<ScanReport scanId={S} />);
    expect(await screen.findByText("semgrep missing")).toBeInTheDocument();
    expect(screen.queryByText("No gaps recorded")).not.toBeInTheDocument();
    unmount();
    m(api.scan).mockResolvedValue(scan());
    render(<ScanReport scanId={S} />);
    expect(await screen.findByText("No gaps recorded")).toBeInTheDocument();
  });

  it("renders tool runs with status, duration, found/stored and error", async () => {
    m(api.scan).mockResolvedValue(
      scan({ tool_runs: [{ tool: "bandit", status: "failed", duration_ms: 1234, findings_total: 9, findings_stored: 5, error: X }] }),
    );
    const { container } = render(<ScanReport scanId={S} />);
    const row = (await screen.findByText("bandit")).closest("tr")!;
    expect(within(row).getByText("failed")).toBeInTheDocument();
    expect(within(row).getByText(/1\.2 s|1234/)).toBeInTheDocument();
    expect(within(row).getByText("5 / 9")).toBeInTheDocument();
    expect(within(row).getByText(X)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });

  it("export link is a same-origin download with the exact href", async () => {
    m(api.scan).mockResolvedValue(scan());
    render(<ScanReport scanId={S} />);
    const a = await screen.findByRole("link", { name: "Export Markdown" });
    expect(a).toHaveAttribute("download", `scan-${S}.md`);
    expect(a).toHaveAttribute("href", `/api/backend/scans/${S}/export.md`);
  });

  it("shows an error from the api", async () => {
    m(api.scan).mockRejectedValue(new ApiError(500, "nope"));
    render(<ScanReport scanId={S} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("nope");
  });
});

describe("/scans/[scanId] page", () => {
  beforeEach(() => m(api.scan).mockReset());

  it("does not call the api for a non-UUID id", () => {
    params.value = { scanId: "../../etc" };
    render(<ScanPage />);
    expect(screen.getByText(/Scan not found/)).toBeInTheDocument();
    expect(api.scan).not.toHaveBeenCalled();
  });

  it("renders the report for a UUID", async () => {
    params.value = { scanId: S };
    m(api.scan).mockResolvedValue(scan({ status: "failed", error: "bad" }));
    render(<ScanPage />);
    await waitFor(() => expect(api.scan).toHaveBeenCalledWith(S));
  });
});
