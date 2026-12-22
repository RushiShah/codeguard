import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { preview: vi.fn(), approve: vi.fn(), posted: vi.fn() } };
});

import { POLL_INTERVAL_MS, POLL_MAX, PostedStatus } from "@/components/PostedStatus";
import { PreviewPanel } from "@/components/PreviewPanel";
import { ApiError, api } from "@/lib/api";
import type { InlineItem, PostedStatus as Posted, Preview } from "@/lib/types";

const R1 = "44444444-4444-4444-4444-444444444444";
const F1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1";
const F2 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2";
const F3 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa3";
const HASH_A = "a".repeat(64);
const HASH_B = "b".repeat(64);
const CONFIRM = "Post this exact preview to GitHub as a comment?";
const XSS = "<img src=x onerror=1>";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function item(o: Partial<InlineItem> = {}): InlineItem {
  return {
    finding_id: F1, path: "src/a.ts", line: 3, severity: "high", title: "One",
    body: "b", eligible: true, selected: false, reason: null, ...o,
  };
}
function preview(o: Partial<Preview> = {}): Preview {
  return {
    summary_body: "Summary", inline: [], preview_hash: HASH_A, write_enabled: true,
    head_sha: "abcdef1234567890", warnings: [], ...o,
  };
}
/** Backend-like preview: selection follows the requested ids, hash depends on selection. */
function selectingPreview(hashFor: (ids: string[]) => string = (ids) => (ids.length ? HASH_B : HASH_A)) {
  return async (_r: string, ids: string[] = []) =>
    preview({
      preview_hash: hashFor(ids),
      inline: [
        item({ finding_id: F1, title: "One", selected: ids.includes(F1) }),
        item({ finding_id: F2, title: "Two", selected: ids.includes(F2) }),
        item({ finding_id: F3, title: "Ineligible", eligible: false, reason: "file not in PR" }),
      ],
    });
}

async function approveAndConfirm() {
  fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
  expect(screen.getByText(CONFIRM)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Yes, post it" }));
}

describe("approve flow", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
  });

  it("confirm shows head sha (7) and inline count; declining sends nothing", async () => {
    m(api.preview).mockImplementation(selectingPreview());
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    fireEvent.click(await screen.findByRole("checkbox", { name: /One/ }));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /One/ })).toBeChecked());
    fireEvent.click(screen.getByRole("button", { name: /Approve/ }));
    const dialog = screen.getByRole("group", { name: "Confirm posting" });
    expect(dialog).toHaveTextContent(CONFIRM);
    expect(dialog).toHaveTextContent("abcdef1");
    expect(dialog).not.toHaveTextContent("abcdef12");
    expect(dialog).toHaveTextContent("1 inline comment");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText(CONFIRM)).toBeNull();
    expect(api.approve).not.toHaveBeenCalled();
  });

  it("Approve sends the displayed preview_hash and only the checked ids", async () => {
    m(api.preview).mockImplementation(selectingPreview());
    m(api.approve).mockResolvedValue({ queued: true, job_id: "j" });
    const onApproved = vi.fn();
    render(<PreviewPanel revisionId={R1} refreshKey={0} onApproved={onApproved} />);
    fireEvent.click(await screen.findByRole("checkbox", { name: /One/ }));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /One/ })).toBeChecked());
    fireEvent.click(screen.getByRole("checkbox", { name: /Two/ }));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /Two/ })).toBeChecked());
    // uncheck One again: its id is removed
    fireEvent.click(screen.getByRole("checkbox", { name: /One/ }));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /One/ })).not.toBeChecked());
    expect(api.preview).toHaveBeenLastCalledWith(R1, [F2]);
    await approveAndConfirm();
    expect(api.approve).toHaveBeenCalledWith(R1, { preview_hash: HASH_B, inline_finding_ids: [F2] });
    await waitFor(() => expect(onApproved).toHaveBeenCalledTimes(1));
    expect(screen.getByText(/Posting queued/)).toBeInTheDocument();
  });

  it("with nothing checked sends the hash and no ids", async () => {
    m(api.preview).mockImplementation(selectingPreview());
    m(api.approve).mockResolvedValue({ queued: true, job_id: "j" });
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    await approveAndConfirm();
    expect(api.approve).toHaveBeenCalledWith(R1, { preview_hash: HASH_A, inline_finding_ids: [] });
  });

  it("double-click on confirm sends one request; Approve disabled while approving", async () => {
    m(api.preview).mockImplementation(selectingPreview());
    let resolve!: (v: unknown) => void;
    m(api.approve).mockReturnValue(new Promise((r) => (resolve = r)));
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    const yes = screen.getByRole("button", { name: "Yes, post it" });
    fireEvent.click(yes);
    fireEvent.click(yes);
    expect(api.approve).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /Approv/ })).toBeDisabled();
    await act(async () => resolve({ queued: true, job_id: "j" }));
  });

  it("Approve is disabled while the preview is loading", async () => {
    let resolve!: (v: Preview) => void;
    m(api.preview).mockResolvedValueOnce(preview()).mockReturnValueOnce(new Promise((r) => (resolve = r)));
    const { rerender } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    expect(await screen.findByRole("button", { name: /Approve/ })).toBeEnabled();
    rerender(<PreviewPanel revisionId={R1} refreshKey={1} />);
    expect(screen.queryByRole("button", { name: /Approve/ })?.hasAttribute("disabled") ?? true).toBe(true);
    await act(async () => resolve(preview()));
    expect(await screen.findByRole("button", { name: /Approve/ })).toBeEnabled();
  });

  it("a 409 shows its detail, reloads the preview, and the next Approve uses the new hash", async () => {
    let hash = HASH_A;
    m(api.preview).mockImplementation(async () => preview({ preview_hash: hash }));
    m(api.approve).mockRejectedValueOnce(new ApiError(409, "preview changed"));
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    await screen.findByRole("button", { name: /Approve/ });
    hash = HASH_B; // the draft/head changed on the server
    await approveAndConfirm();
    expect(api.approve).toHaveBeenLastCalledWith(R1, { preview_hash: HASH_A, inline_finding_ids: [] });
    expect(await screen.findByRole("alert")).toHaveTextContent("preview changed");
    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole("button", { name: /Approve/ })).toBeEnabled());
    m(api.approve).mockResolvedValueOnce({ queued: true, job_id: "j" });
    await approveAndConfirm();
    expect(api.approve).toHaveBeenLastCalledWith(R1, { preview_hash: HASH_B, inline_finding_ids: [] });
  });

  it("a 422 shows its detail and reloads the preview", async () => {
    m(api.preview).mockResolvedValue(preview());
    m(api.approve).mockRejectedValueOnce(new ApiError(422, "Request failed"));
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    await approveAndConfirm();
    expect(await screen.findByRole("alert")).toHaveTextContent("Request failed");
    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(2));
  });

  it("a preview reload while confirming closes the confirm step (never posts the old hash)", async () => {
    let hash = HASH_A;
    m(api.preview).mockImplementation(async () => preview({ preview_hash: hash }));
    const { rerender } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    expect(screen.getByText(CONFIRM)).toBeInTheDocument();
    hash = HASH_B;
    rerender(<PreviewPanel revisionId={R1} refreshKey={1} />);
    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(CONFIRM)).toBeNull();
    m(api.approve).mockResolvedValue({ queued: true, job_id: "j" });
    await approveAndConfirm();
    expect(api.approve).toHaveBeenCalledTimes(1);
    expect(api.approve).toHaveBeenCalledWith(R1, { preview_hash: HASH_B, inline_finding_ids: [] });
  });

  it("becoming dirty while confirming closes the confirm step", async () => {
    m(api.preview).mockResolvedValue(preview());
    const { rerender } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    rerender(<PreviewPanel revisionId={R1} refreshKey={0} dirty />);
    expect(screen.queryByText(CONFIRM)).toBeNull();
    expect(screen.queryByRole("button", { name: "Yes, post it" })).toBeNull();
  });

  it("a preview load error hides the stale preview and Approve", async () => {
    m(api.preview).mockResolvedValueOnce(preview()).mockRejectedValueOnce(new ApiError(404, "no review yet"));
    const { rerender } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    await screen.findByRole("button", { name: /Approve/ });
    rerender(<PreviewPanel revisionId={R1} refreshKey={1} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("no review yet");
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
    expect(screen.queryByTestId("preview-summary")).toBeNull();
  });
});

function posted(status: string | null, o: Partial<Posted> = {}): Posted {
  return {
    summary: null, inline: [],
    last_job: status === null ? null : { status, last_error: null, updated_at: "2026-12-22T10:00:00Z" },
    ...o,
  };
}

describe("PostedStatus", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(0); });
  const tick = () => act(async () => { await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS); });

  it("uses a 3 s interval and 40 polls max", () => {
    expect(POLL_INTERVAL_MS).toBe(3000);
    expect(POLL_MAX).toBe(40);
  });

  it("shows what was already posted on load, as text", async () => {
    m(api.posted).mockResolvedValue(
      posted("done", {
        summary: { status: "posted", github_comment_id: 1, posted_at: "2026-12-22T10:00:00Z", error: null },
        inline: [{ finding_id: F1, path: "src/a.ts", line: 3, status: "failed", error: XSS }],
      }),
    );
    const { container } = render(<PostedStatus revisionId={R1} />);
    await flush();
    expect(screen.getByTestId("posted-summary")).toHaveTextContent("posted");
    expect(screen.getByText(XSS, { exact: false })).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(1);
  });

  it("polls every 3 s and stops on a terminal status", async () => {
    m(api.posted)
      .mockResolvedValueOnce(posted("queued"))
      .mockResolvedValueOnce(posted("running"))
      .mockResolvedValueOnce(
        posted("failed", { last_job: { status: "failed", last_error: "interrupted", updated_at: "x" } }),
      );
    render(<PostedStatus revisionId={R1} pollKey={1} />);
    await flush();
    expect(api.posted).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(2999); });
    expect(api.posted).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(api.posted).toHaveBeenCalledTimes(2);
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(3);
    expect(screen.getByText("interrupted")).toBeInTheDocument();
    await tick();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(3);
  });

  it("stops on done", async () => {
    m(api.posted).mockResolvedValueOnce(posted("running")).mockResolvedValue(posted("done"));
    render(<PostedStatus revisionId={R1} pollKey={1} />);
    await flush();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(2);
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(2);
  });

  it("stops after 40 polls", async () => {
    m(api.posted).mockResolvedValue(posted("running"));
    render(<PostedStatus revisionId={R1} pollKey={1} />);
    await flush();
    for (let i = 0; i < 60; i++) await tick();
    expect(api.posted).toHaveBeenCalledTimes(POLL_MAX);
    expect(screen.getByText(/Stopped checking/)).toBeInTheDocument();
  });

  it("stops polling on unmount", async () => {
    m(api.posted).mockResolvedValue(posted("queued"));
    const { unmount } = render(<PostedStatus revisionId={R1} pollKey={1} />);
    await flush();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(2);
    unmount();
    await tick();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(2);
  });

  it("a new pollKey (after approve) restarts polling", async () => {
    m(api.posted).mockResolvedValueOnce(posted(null)).mockResolvedValueOnce(posted("queued")).mockResolvedValue(posted("done"));
    const { rerender } = render(<PostedStatus revisionId={R1} pollKey={0} />);
    await flush();
    expect(screen.getByText("Nothing posted yet")).toBeInTheDocument();
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(1);
    rerender(<PostedStatus revisionId={R1} pollKey={1} />);
    await flush();
    expect(api.posted).toHaveBeenCalledTimes(2);
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(3);
    await tick();
    expect(api.posted).toHaveBeenCalledTimes(3);
  });

  it("shows last_job.last_error as text", async () => {
    m(api.posted).mockResolvedValue(
      posted("failed", { last_job: { status: "failed", last_error: XSS, updated_at: "x" } }),
    );
    const { container } = render(<PostedStatus revisionId={R1} />);
    await flush();
    expect(screen.getByText(XSS)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });
});
