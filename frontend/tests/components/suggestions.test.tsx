import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: {
      recommendations: vi.fn(), suggest: vi.fn(), rules: vi.fn(), acceptRule: vi.fn(),
      rejectRule: vi.fn(), adoptPack: vi.fn(),
    },
  };
});

import { SUGGEST_POLL_INTERVAL_MS, SUGGEST_POLL_MAX, Suggestions } from "@/components/Suggestions";
import { ApiError, api } from "@/lib/api";
import type { PackRecommendation, Rule } from "@/lib/types";

const P = "22222222-2222-2222-2222-222222222222";
const S1 = "88888888-8888-8888-8888-888888888888";
const S2 = "99999999-9999-9999-9999-999999999999";
const XSS = '<img src=x onerror="alert(1)"><script>x</script>';
const AI_LABEL = "AI-drafted — guidance only, disabled until you accept";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function suggested(o: Partial<Rule> = {}): Rule {
  return {
    id: S1, project_id: P, key: "use-logger", title: "Use the logger", kind: "guidance", ecosystem: "python",
    severity: "low", guidance: "Use logging, not print.\nEvidence: src/app.py", semgrep_yaml: null,
    enabled: false, status: "suggested", origin: "ai", pack: null, updated_at: "2026-12-22T10:00:00Z",
    scope: null, ...o,
  };
}
const REC: PackRecommendation = {
  pack_id: "python-core", ecosystem: "python", title: "Python core", reason: "python detected in the latest import",
};

const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(0); });

function renderIt(onChanged = vi.fn()) {
  const utils = render(<Suggestions projectId={P} onChanged={onChanged} />);
  return { ...utils, onChanged };
}

/** Number of suggested-list loads so far. */
const suggestedLoads = () =>
  m(api.rules).mock.calls.filter(([q]) => q && q.status === "suggested" && q.projectId === P).length;

describe("Suggestions", () => {
  beforeEach(() => {
    Object.values(api).forEach((f) => m(f).mockReset());
    m(api.recommendations).mockResolvedValue([REC]);
    m(api.rules).mockResolvedValue([suggested()]);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("polls every 5 s, 24 refreshes max", () => {
    expect(SUGGEST_POLL_INTERVAL_MS).toBe(5000);
    expect(SUGGEST_POLL_MAX).toBe(24);
  });

  it("renders recommended packs with their reason and adopts only on click", async () => {
    const { onChanged } = renderIt();
    expect(await screen.findByText("Python core")).toBeInTheDocument();
    expect(screen.getByText("python detected in the latest import")).toBeInTheDocument();
    expect(api.recommendations).toHaveBeenCalledWith(P);
    expect(api.adoptPack).not.toHaveBeenCalled();

    let resolve: (v: { created: number; skipped: number }) => void = () => {};
    m(api.adoptPack).mockReturnValue(new Promise((r) => { resolve = r; }));
    m(api.recommendations).mockResolvedValue([]);
    const btn = screen.getByRole("button", { name: "Adopt Python core" });
    fireEvent.click(btn);
    expect(btn).toBeDisabled();
    fireEvent.click(btn);
    expect(api.adoptPack).toHaveBeenCalledTimes(1);
    expect(api.adoptPack).toHaveBeenCalledWith("python-core");
    await act(async () => resolve({ created: 4, skipped: 1 }));
    expect(await screen.findByText(/created 4, skipped 1/i)).toBeInTheDocument();
    // Refreshed: the adopted pack is no longer recommended; the page's rules are refreshed too.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Adopt Python core" })).toBeNull());
    expect(api.recommendations).toHaveBeenCalledTimes(2);
    expect(onChanged).toHaveBeenCalled();
  });

  it("shows an adopt error and keeps the pack", async () => {
    renderIt();
    const btn = await screen.findByRole("button", { name: "Adopt Python core" });
    m(api.adoptPack).mockRejectedValue(new ApiError(409, "adopt in progress"));
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent("adopt in progress");
    expect(btn).not.toBeDisabled();
  });

  it("says when no pack is recommended", async () => {
    m(api.recommendations).mockResolvedValue([]);
    renderIt();
    expect(await screen.findByText(/no starter packs to recommend/i)).toBeInTheDocument();
  });

  it("lists suggested rules with the AI-drafted label, key, title, severity and guidance", async () => {
    renderIt();
    const item = await screen.findByTestId(`suggested-${S1}`);
    expect(api.rules).toHaveBeenCalledWith({ projectId: P, status: "suggested" });
    expect(within(item).getByText("use-logger")).toBeInTheDocument();
    expect(within(item).getByText("Use the logger")).toBeInTheDocument();
    expect(within(item).getByText("low")).toBeInTheDocument();
    expect(within(item).getByText(AI_LABEL)).toBeInTheDocument();
    expect(within(item).getByText(/Evidence: src\/app\.py/)).toBeInTheDocument();
  });

  it("renders AI-drafted text containing HTML literally", async () => {
    m(api.rules).mockResolvedValue([suggested({ key: XSS, title: XSS, guidance: `${XSS}\nEvidence: ${XSS}` })]);
    const { container } = renderIt();
    const item = await screen.findByTestId(`suggested-${S1}`);
    expect(within(item).getAllByText(XSS).length).toBeGreaterThanOrEqual(2);
    expect(within(item).getByText(new RegExp(`Evidence: ${XSS.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`))).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
  });

  it("says when there are no suggested rules", async () => {
    m(api.rules).mockResolvedValue([]);
    renderIt();
    expect(await screen.findByText(/no ai-drafted rules waiting/i)).toBeInTheDocument();
  });

  it("accept calls the accept endpoint, disables while in flight and removes the row", async () => {
    const { onChanged } = renderIt();
    await screen.findByTestId(`suggested-${S1}`);
    let resolve: (v: Rule) => void = () => {};
    m(api.acceptRule).mockReturnValue(new Promise((r) => { resolve = r; }));
    const accept = screen.getByRole("button", { name: "Accept use-logger" });
    const reject = screen.getByRole("button", { name: "Reject use-logger" });
    fireEvent.click(accept);
    expect(accept).toBeDisabled();
    expect(reject).toBeDisabled();
    fireEvent.click(accept);
    expect(api.acceptRule).toHaveBeenCalledTimes(1);
    expect(api.acceptRule).toHaveBeenCalledWith(S1);
    expect(api.rejectRule).not.toHaveBeenCalled();
    m(api.rules).mockResolvedValue([]);
    await act(async () => resolve(suggested({ status: "active" })));
    await waitFor(() => expect(screen.queryByTestId(`suggested-${S1}`)).toBeNull());
    expect(onChanged).toHaveBeenCalled();
  });

  it("reject calls the reject endpoint and removes the row", async () => {
    m(api.rules).mockResolvedValue([suggested(), suggested({ id: S2, key: "other" })]);
    renderIt();
    await screen.findByTestId(`suggested-${S1}`);
    m(api.rejectRule).mockResolvedValue(suggested({ status: "rejected" }));
    m(api.rules).mockResolvedValue([suggested({ id: S2, key: "other" })]);
    fireEvent.click(screen.getByRole("button", { name: "Reject use-logger" }));
    await waitFor(() => expect(screen.queryByTestId(`suggested-${S1}`)).toBeNull());
    expect(api.rejectRule).toHaveBeenCalledWith(S1);
    expect(api.acceptRule).not.toHaveBeenCalled();
    expect(screen.getByTestId(`suggested-${S2}`)).toBeInTheDocument();
  });

  it("accept conflict shows the fixed reason and the row stays", async () => {
    const { onChanged } = renderIt();
    await screen.findByTestId(`suggested-${S1}`);
    m(api.acceptRule).mockRejectedValue(new ApiError(409, "key exists at org level"));
    const accept = screen.getByRole("button", { name: "Accept use-logger" });
    fireEvent.click(accept);
    expect(await screen.findByRole("alert")).toHaveTextContent("key exists at org level");
    expect(screen.getByTestId(`suggested-${S1}`)).toBeInTheDocument();
    expect(accept).not.toBeDisabled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("explains that drafting needs full AI privacy, sends redacted samples and drafts are disabled", async () => {
    renderIt();
    await screen.findByTestId(`suggested-${S1}`);
    expect(screen.getByText(/full ai/i)).toBeInTheDocument();
    expect(screen.getByText(/redacted/i)).toBeInTheDocument();
  });

  it.each([
    "privacy mode", "not enabled", "no snapshot", "no source files",
    "too many pending suggestions", "suggestion in progress",
  ])("suggest 409 %s shows the backend's reason and re-enables the button", async (detail) => {
    renderIt();
    await screen.findByTestId(`suggested-${S1}`);
    m(api.suggest).mockRejectedValue(new ApiError(409, detail));
    const btn = screen.getByRole("button", { name: "Draft rules from this codebase" });
    fireEvent.click(btn);
    expect(await screen.findByRole("alert")).toHaveTextContent(detail);
    expect(btn).not.toBeDisabled();
    expect(screen.queryByText("Queued")).toBeNull();
  });

  it("suggest queued: shows Queued, disables the button, refreshes every 5 s and stops after 24", async () => {
    vi.useFakeTimers();
    renderIt();
    await flush();
    expect(suggestedLoads()).toBe(1);
    let resolve: (v: { queued: boolean; job_id: string }) => void = () => {};
    m(api.suggest).mockReturnValue(new Promise((r) => { resolve = r; }));
    const btn = screen.getByRole("button", { name: "Draft rules from this codebase" });
    fireEvent.click(btn);
    expect(btn).toBeDisabled();
    fireEvent.click(btn);
    expect(api.suggest).toHaveBeenCalledTimes(1);
    expect(api.suggest).toHaveBeenCalledWith(P);
    await act(async () => resolve({ queued: true, job_id: "j1" }));
    await flush();
    expect(screen.getByText("Queued")).toBeInTheDocument();
    expect(btn).toBeDisabled();
    const before = suggestedLoads();
    await act(async () => { await vi.advanceTimersByTimeAsync(4999); });
    expect(suggestedLoads()).toBe(before);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(suggestedLoads()).toBe(before + 1);
    for (let i = 1; i < 24; i++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    }
    expect(suggestedLoads()).toBe(before + 24);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000 * 5); });
    expect(suggestedLoads()).toBe(before + 24);
    expect(screen.queryByText("Queued")).toBeNull();
    expect(btn).not.toBeDisabled();
  });

  it("stops polling on unmount", async () => {
    vi.useFakeTimers();
    const { unmount } = renderIt();
    await flush();
    m(api.suggest).mockResolvedValue({ queued: true, job_id: "j1" });
    fireEvent.click(screen.getByRole("button", { name: "Draft rules from this codebase" }));
    await flush();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    const before = suggestedLoads();
    unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000 * 10); });
    expect(suggestedLoads()).toBe(before);
    expect(vi.getTimerCount()).toBe(0);
  });
});
