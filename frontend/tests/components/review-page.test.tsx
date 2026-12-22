import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const params = vi.hoisted(() => ({ value: { pullId: "" } as Record<string, string> }));
vi.mock("next/navigation", () => ({ useParams: () => params.value }));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: {
      pull: vi.fn(), review: vi.fn(), analysis: vi.fn(), findings: vi.fn(), files: vi.fn(), toolRuns: vi.fn(),
      draft: vi.fn(), saveDraft: vi.fn(), preview: vi.fn(), approve: vi.fn(), posted: vi.fn(),
    },
  };
});

import PullPage from "@/app/pulls/[pullId]/page";
import { ApiError, api } from "@/lib/api";
import type { Analysis, PullDetail, Review, Revision } from "@/lib/types";

const PULL = "11111111-1111-1111-1111-111111111111";
const R1 = "44444444-4444-4444-4444-444444444444";
const R0 = "55555555-5555-5555-5555-555555555555";
const XSS = "<script>alert(1)</script> [x](javascript:alert(1)) <img src=x onerror=alert(1)>";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function rev(o: Partial<Revision> = {}): Revision {
  return {
    id: R1, head_sha: "abcdef1234567", base_sha: "000", status: "ready", error: null, snapshot_id: null,
    files_total: 1, patches_truncated: false, created_at: "2026-12-20T10:00:00Z", ...o,
  };
}
function pull(o: Partial<PullDetail> = {}): PullDetail {
  return {
    id: PULL, number: 42, title: "Add login", author: "alice", state: "open", draft: false,
    base_ref: "main", head_ref: "feat", head_repo: "o/r", html_url: "https://github.com/o/r/pull/42",
    latest_head_sha: "abcdef1234567", latest_revision_status: "ready",
    revisions: [rev(), rev({ id: R0, head_sha: "0ld5ha0000000", created_at: "2026-12-19T10:00:00Z" })],
    ...o,
  };
}
function review(o: Partial<Review> = {}): Review {
  return {
    revision_id: R1, recommendation: "request_changes",
    recommendation_reasons: ["1 high tool finding in the diff", "Secrets detected"],
    risk_level: "high", ai_status: "done", ai_error: null, ai_model: "m", ai_summary: "Looks risky",
    ai_change_request: null, inputs_incomplete: false, input_tokens: 1, output_tokens: 1, stats: {},
    created_at: "2026-12-20T10:00:00Z", counts: {}, ...o,
  };
}
function analysis(o: Partial<Analysis> = {}): Analysis {
  return {
    revision_id: R1, status: "done", risk_level: "high", risk_reasons: ["Touches auth code"],
    changed_symbols: [], impacts: [], stats: {}, created_at: "2026-12-20T10:00:00Z", ...o,
  };
}

describe("review page", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
    params.value = { pullId: PULL };
    m(api.pull).mockResolvedValue(pull());
    m(api.review).mockResolvedValue(review());
    m(api.analysis).mockResolvedValue(analysis());
    m(api.findings).mockResolvedValue({ items: [], total: 0 });
    m(api.files).mockResolvedValue([
      { path: "src/a.ts", previous_path: null, status: "modified", additions: 5, deletions: 2,
        patch_available: true, changed_ranges: [] },
    ]);
    m(api.toolRuns).mockResolvedValue([
      { tool: "semgrep", status: "done", duration_ms: 10, findings_total: 0, findings_stored: 0, error: null },
    ]);
    m(api.draft).mockResolvedValue({ body: "Draft", is_default: true, updated_at: null });
    m(api.preview).mockResolvedValue({
      summary_body: "Summary", inline: [], preview_hash: "a".repeat(64), write_enabled: false,
      head_sha: "abcdef1234567", warnings: [],
    });
    m(api.posted).mockResolvedValue({ summary: null, inline: [], last_job: null });
  });

  it("header renders PR, recommendation with reasons, risk with reasons", async () => {
    render(<PullPage />);
    expect(await screen.findByText("Request changes")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("#42 Add login");
    expect(screen.getByText(/alice/)).toBeInTheDocument();
    expect(screen.getByText("1 high tool finding in the diff")).toBeInTheDocument();
    expect(screen.getByText("Secrets detected")).toBeInTheDocument();
    const riskReasons = await screen.findByRole("list", { name: "Risk reasons" });
    expect(riskReasons).toHaveTextContent("Touches auth code");
    expect(riskReasons.parentElement!.querySelector(".badge")).toHaveTextContent("high");
    const gh = screen.getByRole("link", { name: /github/i });
    expect(gh).toHaveAttribute("href", "https://github.com/o/r/pull/42");
    expect(gh).toHaveAttribute("rel", "noopener noreferrer");
    expect(api.review).toHaveBeenCalledWith(R1);
    expect(api.findings).toHaveBeenCalledWith(R1, expect.objectContaining({ offset: 0 }));
  });

  it("picks the revision matching latest_head_sha and the selector switches", async () => {
    m(api.pull).mockResolvedValue(
      pull({ revisions: [rev({ id: R0, head_sha: "0ld5ha0000000" }), rev()] }),
    );
    render(<PullPage />);
    await screen.findByText("Request changes");
    expect(api.review).toHaveBeenCalledWith(R1);
    const select = screen.getByLabelText("Revision") as HTMLSelectElement;
    expect(select.value).toBe(R1);
    expect(within(select).getAllByRole("option")).toHaveLength(2);
    fireEvent.change(select, { target: { value: R0 } });
    await waitFor(() => expect(api.review).toHaveBeenCalledWith(R0));
  });

  it("html_url not on github renders no link", async () => {
    m(api.pull).mockResolvedValue(pull({ html_url: "javascript:alert(1)" }));
    const { container } = render(<PullPage />);
    await screen.findByText("Request changes");
    expect(container.querySelector("a")).toBeNull();
  });

  it("AI summary and change request render literally with label", async () => {
    m(api.review).mockResolvedValue(
      review({ ai_summary: XSS, ai_change_request: XSS, recommendation_reasons: [XSS] }),
    );
    const { container } = render(<PullPage />);
    const box = await screen.findByLabelText("AI summary (AI-generated, may be wrong)");
    expect(box).toHaveTextContent(XSS);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    for (const a of Array.from(container.querySelectorAll("a"))) {
      expect(a.getAttribute("href")).not.toMatch(/javascript/i);
    }
    expect(container.querySelectorAll("a")).toHaveLength(1); // only the GitHub link
  });

  it("inputs_incomplete banner", async () => {
    m(api.review).mockResolvedValue(review({ inputs_incomplete: true }));
    render(<PullPage />);
    expect(await screen.findByText("Some inputs were incomplete")).toBeInTheDocument();
  });

  it("ai_status not done shows fixed text and ai_error as text", async () => {
    m(api.review).mockResolvedValue(review({ ai_status: "failed", ai_error: XSS, ai_summary: null }));
    const { container } = render(<PullPage />);
    expect(await screen.findByText("AI review failed; tool findings are still shown.")).toBeInTheDocument();
    expect(screen.getByText(XSS, { exact: false })).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
  });

  it("no banner when ai_status is done", async () => {
    render(<PullPage />);
    await screen.findByText("Request changes");
    expect(screen.queryByTestId("ai-status-banner")).toBeNull();
  });

  it("404 no review yet shows not-generated state with revision status", async () => {
    m(api.review).mockRejectedValue(new ApiError(404, "no review yet"));
    m(api.analysis).mockRejectedValue(new ApiError(404, "no analysis yet"));
    render(<PullPage />);
    expect(await screen.findByText("Review not generated yet")).toBeInTheDocument();
    expect(screen.getByTestId("revision-status")).toHaveTextContent("ready");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("pending revision shows Reload which refetches", async () => {
    m(api.pull).mockResolvedValue(pull({ revisions: [rev({ status: "pending" })] }));
    m(api.review).mockRejectedValue(new ApiError(404, "no review yet"));
    render(<PullPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reload" }));
    await waitFor(() => expect(api.pull).toHaveBeenCalledTimes(2));
  });

  it("revision error is shown as text", async () => {
    m(api.pull).mockResolvedValue(pull({ revisions: [rev({ status: "failed", error: XSS })] }));
    m(api.review).mockRejectedValue(new ApiError(404, "no review yet"));
    const { container } = render(<PullPage />);
    expect(await screen.findByText(XSS, { exact: false })).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
  });

  it("files list shows +/- counts", async () => {
    render(<PullPage />);
    expect(await screen.findByText("src/a.ts")).toBeInTheDocument();
    expect(screen.getByText("+5")).toBeInTheDocument();
    expect(screen.getByText("−2")).toBeInTheDocument();
  });

  it("zero findings message on the page", async () => {
    render(<PullPage />);
    expect(await screen.findByText("No findings")).toBeInTheDocument();
  });

  it("has a posting slot for Task 8", async () => {
    render(<PullPage />);
    await screen.findByText("Request changes");
    expect(screen.getByTestId("posting-slot")).toBeInTheDocument();
  });

  it("non-UUID route param shows an error box, no crash", async () => {
    params.value = { pullId: "not-a-uuid" };
    const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    m(api.pull).mockImplementation((id: string) => actual.api.pull(id));
    render(<PullPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid id");
    expect(api.review).not.toHaveBeenCalled();
  });

  it("pull with no revisions", async () => {
    m(api.pull).mockResolvedValue(pull({ revisions: [] }));
    render(<PullPage />);
    expect(await screen.findByText("No revision yet")).toBeInTheDocument();
    expect(api.review).not.toHaveBeenCalled();
  });
});
