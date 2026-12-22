import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
import { DRAFT_MAX_CHARS, DraftPanel } from "@/components/DraftPanel";
import { PreviewPanel } from "@/components/PreviewPanel";
import { api } from "@/lib/api";
import type { InlineItem, Preview, PullDetail, Review } from "@/lib/types";

const PULL = "11111111-1111-1111-1111-111111111111";
const R1 = "44444444-4444-4444-4444-444444444444";
const F1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1";
const F2 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2";
const F3 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa3";
const HASH_A = "a".repeat(64);
const XSS = "<img src=x onerror=1> <script>alert(1)</script>";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function item(o: Partial<InlineItem> = {}): InlineItem {
  return {
    finding_id: F1, path: "src/a.ts", line: 3, severity: "high", title: "SQL injection",
    body: "Use parameters", eligible: true, selected: false, reason: null, ...o,
  };
}
function preview(o: Partial<Preview> = {}): Preview {
  return {
    summary_body: "## CodeGuard review\nPlease fix", inline: [], preview_hash: HASH_A,
    write_enabled: true, head_sha: "abcdef1234567890", warnings: [], ...o,
  };
}

describe("DraftPanel", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
  });

  it("uses the backend's draft max length", () => {
    expect(DRAFT_MAX_CHARS).toBe(20000);
  });

  it("prefills from api.draft and shows the default-text note", async () => {
    m(api.draft).mockResolvedValue({ body: "Default body", is_default: true, updated_at: null });
    render(<DraftPanel revisionId={R1} onSaved={() => {}} />);
    const box = (await screen.findByLabelText("Draft change request")) as HTMLTextAreaElement;
    expect(box.value).toBe("Default body");
    expect(screen.getByText(/Default text/)).toBeInTheDocument();
    expect(api.draft).toHaveBeenCalledWith(R1);
  });

  it("save sends the exact body, shows unsaved indicator until saved, then calls onSaved", async () => {
    m(api.draft).mockResolvedValue({ body: "Old", is_default: false, updated_at: "2026-12-20T10:00:00Z" });
    let resolveSave!: (v: unknown) => void;
    m(api.saveDraft).mockReturnValue(new Promise((r) => (resolveSave = r)));
    const onSaved = vi.fn();
    const onDirty = vi.fn();
    render(<DraftPanel revisionId={R1} onSaved={onSaved} onDirtyChange={onDirty} />);
    const box = await screen.findByLabelText("Draft change request");
    expect(screen.queryByText("Unsaved changes")).toBeNull();
    fireEvent.change(box, { target: { value: "  New <b>text</b>\n" } });
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(onDirty).toHaveBeenLastCalledWith(true);
    const save = screen.getByRole("button", { name: "Save draft" });
    fireEvent.click(save);
    expect(api.saveDraft).toHaveBeenCalledWith(R1, { body: "  New <b>text</b>\n" });
    expect(screen.getByRole("button", { name: /Saving/ })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /Saving/ }));
    expect(api.saveDraft).toHaveBeenCalledTimes(1);
    await act(async () => resolveSave({ body: "New <b>text</b>", is_default: false, updated_at: "2026-12-22T10:00:00Z" }));
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Unsaved changes")).toBeNull();
    expect(onDirty).toHaveBeenLastCalledWith(false);
    expect((box as HTMLTextAreaElement).value).toBe("New <b>text</b>");
  });

  it("blocks an empty body client-side", async () => {
    m(api.draft).mockResolvedValue({ body: "Old", is_default: false, updated_at: null });
    render(<DraftPanel revisionId={R1} onSaved={() => {}} />);
    const box = await screen.findByLabelText("Draft change request");
    fireEvent.change(box, { target: { value: "   \n " } });
    expect(screen.getByText("The draft must not be empty.")).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save draft" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(api.saveDraft).not.toHaveBeenCalled();
  });

  it("blocks a body over the max length client-side", async () => {
    m(api.draft).mockResolvedValue({ body: "Old", is_default: false, updated_at: null });
    render(<DraftPanel revisionId={R1} onSaved={() => {}} />);
    const box = await screen.findByLabelText("Draft change request");
    fireEvent.change(box, { target: { value: "x".repeat(DRAFT_MAX_CHARS + 1) } });
    expect(screen.getByText(`The draft must be at most ${DRAFT_MAX_CHARS} characters.`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save draft" })).toBeDisabled();
  });

  it("save error shows detail and keeps unsaved state", async () => {
    const { ApiError } = await import("@/lib/api");
    m(api.draft).mockResolvedValue({ body: "Old", is_default: false, updated_at: null });
    m(api.saveDraft).mockRejectedValue(new ApiError(404, "no review yet"));
    const onSaved = vi.fn();
    render(<DraftPanel revisionId={R1} onSaved={onSaved} />);
    fireEvent.change(await screen.findByLabelText("Draft change request"), { target: { value: "New" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("no review yet");
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
  });
});

describe("PreviewPanel", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
  });

  it("shows summary_body literally in <pre>, head sha and warnings", async () => {
    m(api.preview).mockResolvedValue(preview({ summary_body: XSS, warnings: ["No saved draft"] }));
    const { container } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    const pre = await screen.findByTestId("preview-summary");
    expect(pre.tagName).toBe("PRE");
    expect(pre.textContent).toBe(XSS);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText("abcdef1234567890")).toBeInTheDocument();
    expect(screen.getByText("No saved draft")).toBeInTheDocument();
    expect(api.preview).toHaveBeenCalledWith(R1, []);
  });

  it("inline bodies and titles render as text", async () => {
    m(api.preview).mockResolvedValue(preview({ inline: [item({ title: XSS, body: XSS })] }));
    const { container } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    await screen.findByTestId("preview-summary");
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getAllByText(XSS, { exact: false }).length).toBeGreaterThan(0);
  });

  it("refetches on refreshKey change and resets selection to the backend's", async () => {
    m(api.preview).mockImplementation(async (_r: string, ids: string[]) =>
      preview({ inline: [item({ selected: ids.includes(F1) })] }),
    );
    const { rerender } = render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    const box = await screen.findByRole("checkbox", { name: /SQL injection/ });
    fireEvent.click(box);
    await waitFor(() => expect(api.preview).toHaveBeenLastCalledWith(R1, [F1]));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /SQL injection/ })).toBeChecked());
    rerender(<PreviewPanel revisionId={R1} refreshKey={1} />);
    await waitFor(() => expect(api.preview).toHaveBeenLastCalledWith(R1, []));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: /SQL injection/ })).not.toBeChecked());
  });

  it("ineligible items are listed disabled with their reason", async () => {
    m(api.preview).mockResolvedValue(
      preview({ inline: [item({ finding_id: F2, title: "Outside", eligible: false, reason: "line not in diff" })] }),
    );
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    const box = await screen.findByRole("checkbox", { name: /Outside/ });
    expect(box).toBeDisabled();
    expect(box).not.toBeChecked();
    expect(screen.getByText("line not in diff")).toBeInTheDocument();
    fireEvent.click(box);
    expect(api.preview).toHaveBeenCalledTimes(1);
  });

  it("checkboxes follow the backend's selected flag", async () => {
    m(api.preview).mockResolvedValue(
      preview({ inline: [item({ selected: true }), item({ finding_id: F3, title: "Other", selected: false })] }),
    );
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    expect(await screen.findByRole("checkbox", { name: /SQL injection/ })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /Other/ })).not.toBeChecked();
  });

  it("write_enabled=false shows the notice and no Approve button", async () => {
    m(api.preview).mockResolvedValue(preview({ write_enabled: false }));
    render(<PreviewPanel revisionId={R1} refreshKey={0} />);
    expect(await screen.findByText("Posting is disabled on the server (GITHUB_WRITE_ENABLED)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
  });

  it("unsaved draft edits disable Approve with an explanation", async () => {
    m(api.preview).mockResolvedValue(preview());
    render(<PreviewPanel revisionId={R1} refreshKey={0} dirty />);
    const btn = await screen.findByRole("button", { name: /Approve/ });
    expect(btn).toBeDisabled();
    expect(screen.getByText(/Save the draft before approving/)).toBeInTheDocument();
    fireEvent.click(btn);
    expect(screen.queryByText("Post this exact preview to GitHub as a comment?")).toBeNull();
    expect(api.approve).not.toHaveBeenCalled();
  });
});

describe("review page posting integration", () => {
  beforeEach(() => {
    for (const f of Object.values(api)) m(f).mockReset();
    params.value = { pullId: PULL };
    const pull: PullDetail = {
      id: PULL, number: 42, title: "Add login", author: "alice", state: "open", draft: false,
      base_ref: "main", head_ref: "feat", head_repo: "o/r", html_url: "https://github.com/o/r/pull/42",
      latest_head_sha: "abcdef1234567", latest_revision_status: "ready",
      revisions: [{
        id: R1, head_sha: "abcdef1234567", base_sha: "000", status: "ready", error: null, snapshot_id: null,
        files_total: 1, patches_truncated: false, created_at: "2026-12-20T10:00:00Z",
      }],
    };
    const review: Review = {
      revision_id: R1, recommendation: "request_changes", recommendation_reasons: [], risk_level: "high",
      ai_status: "done", ai_error: null, ai_model: "m", ai_summary: "s", ai_change_request: "CR TEXT",
      inputs_incomplete: false, input_tokens: 1, output_tokens: 1, stats: {}, created_at: "2026-12-20T10:00:00Z",
      counts: {},
    };
    m(api.pull).mockResolvedValue(pull);
    m(api.review).mockResolvedValue(review);
    m(api.analysis).mockResolvedValue({
      revision_id: R1, status: "done", risk_level: "high", risk_reasons: [], changed_symbols: [], impacts: [],
      stats: {}, created_at: "2026-12-20T10:00:00Z",
    });
    m(api.findings).mockResolvedValue({ items: [], total: 0 });
    m(api.files).mockResolvedValue([]);
    m(api.toolRuns).mockResolvedValue([]);
    m(api.draft).mockResolvedValue({ body: "Draft", is_default: false, updated_at: null });
    m(api.preview).mockResolvedValue(preview());
    m(api.posted).mockResolvedValue({ summary: null, inline: [], last_job: null });
  });

  it("mounts the posting panels in the slot; saving refetches the preview; unsaved edits disable Approve", async () => {
    m(api.saveDraft).mockResolvedValue({ body: "Edited", is_default: false, updated_at: "2026-12-22T10:00:00Z" });
    render(<PullPage />);
    const slot = await screen.findByTestId("posting-slot");
    const box = await within(slot).findByLabelText("Draft change request");
    await within(slot).findByTestId("preview-summary");
    expect(api.preview).toHaveBeenCalledTimes(1);
    expect(within(slot).getByRole("button", { name: /Approve/ })).toBeEnabled();
    fireEvent.change(box, { target: { value: "Edited" } });
    expect(within(slot).getByRole("button", { name: /Approve/ })).toBeDisabled();
    fireEvent.click(within(slot).getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(within(slot).getByRole("button", { name: /Approve/ })).toBeEnabled());
    expect(api.saveDraft).toHaveBeenCalledWith(R1, { body: "Edited" });
    // Task 7 already shows ai_change_request; the slot does not repeat it.
    expect(within(slot).queryByText("CR TEXT")).toBeNull();
  });
});
