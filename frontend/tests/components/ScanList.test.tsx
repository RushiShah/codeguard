import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { scans: vi.fn() } };
});

import ScansPage from "@/app/scans/page";
import { ScanList } from "@/components/ScanList";
import { SCAN_POLL_INTERVAL_MS, SCAN_POLL_MAX } from "@/lib/usePolling";
import { ApiError, api } from "@/lib/api";
import type { ScanListItem } from "@/lib/types";

const A = "11111111-1111-1111-1111-111111111111";
const B = "33333333-3333-3333-3333-333333333333";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function item(o: Partial<ScanListItem> = {}): ScanListItem {
  return {
    id: A, project_id: "p", snapshot_id: "s", status: "ready", error: null, started_at: null, finished_at: null,
    created_at: "2026-12-22T10:00:00Z", ai_status: "done", ai_error: null, ai_model: "m", ai_summary: null,
    input_tokens: 0, output_tokens: 0, project_name: "Proj", snapshot_ref: "main@abc123", findings_total: 5,
    severity_counts: { high: 3, low: 2 }, ...o,
  };
}
const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(0); });

describe("ScanList", () => {
  it("renders rows with link targets, status, severity counts", () => {
    render(<ScanList items={[item(), item({ id: B, project_name: "Other", status: "failed", snapshot_ref: "dev@def456", severity_counts: {} })]} />);
    expect(screen.getByRole("link", { name: /Proj/ })).toHaveAttribute("href", `/scans/${A}`);
    expect(screen.getByRole("link", { name: /Other/ })).toHaveAttribute("href", `/scans/${B}`);
    expect(screen.getByText("main@abc123")).toBeInTheDocument();
    expect(screen.getByText("ready")).toBeInTheDocument();
    expect(screen.getByText("failed")).toBeInTheDocument();
    expect(screen.getByText("high")).toBeInTheDocument();
    expect(screen.getByText("3")).toBeInTheDocument();
  });

  it("renders a row with an invalid id as plain text, no link", () => {
    render(<ScanList items={[item({ id: "../x?y", project_name: "Bad row" })]} />);
    expect(screen.getByText("Bad row")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("renders hostile project names as text", () => {
    const { container } = render(<ScanList items={[item({ project_name: "<img src=x onerror=alert(1)>" })]} />);
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });
});

describe("Scans page", () => {
  beforeEach(() => { m(api.scans).mockReset(); });
  afterEach(() => vi.useRealTimers());

  it("shows an empty state", async () => {
    m(api.scans).mockResolvedValue([]);
    render(<ScansPage />);
    expect(await screen.findByText(/No scans yet/)).toBeInTheDocument();
  });

  it("shows an error", async () => {
    m(api.scans).mockImplementation(() => Promise.reject(new ApiError(500, "boom")));
    render(<ScansPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  });

  it("polls every 5 s while a scan is not final, then stops", async () => {
    expect(SCAN_POLL_INTERVAL_MS).toBe(5000);
    expect(SCAN_POLL_MAX).toBe(120);
    vi.useFakeTimers();
    m(api.scans).mockResolvedValueOnce([item({ status: "running" })]).mockResolvedValue([item({ status: "ready" })]);
    render(<ScansPage />);
    await flush();
    expect(api.scans).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.scans).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(api.scans).toHaveBeenCalledTimes(2);
  });

  it("does not poll when everything is final", async () => {
    vi.useFakeTimers();
    m(api.scans).mockResolvedValue([item()]);
    render(<ScansPage />);
    await flush();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(api.scans).toHaveBeenCalledTimes(1);
  });

  it("stops after 120 polls", async () => {
    vi.useFakeTimers();
    m(api.scans).mockResolvedValue([item({ status: "queued" })]);
    render(<ScansPage />);
    await flush();
    for (let i = 0; i < 130; i++) await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.scans).toHaveBeenCalledTimes(1 + 120);
  });
});
