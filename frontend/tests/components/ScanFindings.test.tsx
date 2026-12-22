import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { scanFindings: vi.fn() } };
});

import { SCAN_PAGE_SIZE, ScanFindings } from "@/components/ScanFindings";
import { api } from "@/lib/api";
import type { ScanFinding } from "@/lib/types";

const S = "44444444-4444-4444-4444-444444444444";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;
let n = 0;
function f(o: Partial<ScanFinding> = {}): ScanFinding {
  n += 1;
  return {
    id: `f${n}`, tool: "semgrep", rule_id: "r1", severity: "high", confidence: "high", source: "tool_confirmed",
    title: `Finding ${n}`, description: "", path: "app/db.py", start_line: 10, end_line: 12, snippet: "cur.execute(q)",
    why: "because", suggested_fix: "use params", triage: null, triage_note: null, hotspot_rank: null, ...o,
  };
}
const page = (count: number, total = count) => ({ items: Array.from({ length: count }, () => f()), total });
const lastQuery = () => m(api.scanFindings).mock.calls.at(-1)![1];
const renderIt = () => render(<ScanFindings scanId={S} tools={["semgrep", "bandit"]} />);

describe("ScanFindings", () => {
  beforeEach(() => {
    m(api.scanFindings).mockReset();
    n = 0;
  });

  it("requests the first page of 50 and shows total and empty state", async () => {
    m(api.scanFindings).mockResolvedValue({ items: [], total: 0 });
    renderIt();
    expect(await screen.findByText("No findings match")).toBeInTheDocument();
    expect(api.scanFindings).toHaveBeenCalledWith(S, expect.objectContaining({ limit: 50, offset: 0 }));
    expect(SCAN_PAGE_SIZE).toBe(50);
  });

  it("renders cards with badges, location, snippet and labelled fix", async () => {
    m(api.scanFindings).mockResolvedValue({
      items: [f({ title: "SQLi", source: "ai_suspected", triage: "likely_false_positive", triage_note: "note", start_line: 4 })],
      total: 1,
    });
    renderIt();
    expect(await screen.findByText("SQLi")).toBeInTheDocument();
    const card = screen.getByTestId("finding");
    expect(within(card).getByText("AI-suspected")).toBeInTheDocument();
    expect(within(card).getByText("Likely false positive")).toBeInTheDocument();
    expect(screen.getByText("app/db.py:4-12")).toBeInTheDocument();
    expect(screen.getByText("cur.execute(q)").tagName).toBe("PRE");
    expect(screen.getByText("Suggested fix (not applied)")).toBeInTheDocument();
    expect(screen.getByText("use params").tagName).toBe("PRE");
    expect(screen.getByText(/untrusted/i)).toBeInTheDocument();
    expect(screen.getByText("note")).toBeInTheDocument();
  });

  it("renders hostile text literally", async () => {
    const X = "<img src=x onerror=alert(1)>";
    m(api.scanFindings).mockResolvedValue({
      items: [f({ title: X, path: "a`b|c.py", snippet: "</pre><script>x</script>", why: X, suggested_fix: X, triage: "unsure", triage_note: X })],
      total: 1,
    });
    const { container } = renderIt();
    expect(await screen.findByText("a`b|c.py:10-12")).toBeInTheDocument();
    expect(screen.getByText("</pre><script>x</script>")).toBeInTheDocument();
    expect(screen.getAllByText(X).length).toBeGreaterThanOrEqual(3);
    expect(container.querySelector("img, script, a")).toBeNull();
  });

  it("filters send matching query and reset the offset", async () => {
    m(api.scanFindings).mockResolvedValue(page(50, 120));
    renderIt();
    await screen.findAllByTestId("finding");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(lastQuery().offset).toBe(50));
    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "high" } });
    await waitFor(() => expect(lastQuery()).toMatchObject({ severity: "high", offset: 0 }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Next" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(lastQuery().offset).toBe(50));
    fireEvent.change(screen.getByLabelText("Source"), { target: { value: "ai_suspected" } });
    await waitFor(() => expect(lastQuery()).toMatchObject({ source: "ai_suspected", severity: "high", offset: 0 }));
    fireEvent.change(screen.getByLabelText("Tool"), { target: { value: "bandit" } });
    await waitFor(() => expect(lastQuery()).toMatchObject({ tool: "bandit", offset: 0 }));
    fireEvent.click(screen.getByLabelText("Show likely false positives"));
    await waitFor(() => expect(lastQuery()).toMatchObject({ includeFalsePositives: true, offset: 0 }));
  });

  it("does not send includeFalsePositives by default", async () => {
    m(api.scanFindings).mockResolvedValue(page(1));
    renderIt();
    await screen.findAllByTestId("finding");
    expect(lastQuery().includeFalsePositives).toBeFalsy();
  });

  it("applies the path filter only on submit and resets the offset", async () => {
    m(api.scanFindings).mockResolvedValue(page(50, 120));
    renderIt();
    await screen.findAllByTestId("finding");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(lastQuery().offset).toBe(50));
    const calls = m(api.scanFindings).mock.calls.length;
    fireEvent.change(screen.getByLabelText("Path contains"), { target: { value: "auth" } });
    expect(m(api.scanFindings).mock.calls.length).toBe(calls);
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ q: "auth", offset: 0 }));
  });

  it("pages with Prev/Next, disabled at the ends", async () => {
    m(api.scanFindings).mockResolvedValue(page(50, 120));
    renderIt();
    await screen.findAllByTestId("finding");
    expect(screen.getByText("120 total")).toBeInTheDocument();
    const prev = screen.getByRole("button", { name: "Previous" });
    const next = screen.getByRole("button", { name: "Next" });
    expect(prev).toBeDisabled();
    expect(next).toBeEnabled();
    fireEvent.click(next);
    await waitFor(() => expect(lastQuery().offset).toBe(50));
    await waitFor(() => expect(screen.getByRole("button", { name: "Previous" })).toBeEnabled());
    await waitFor(() => expect(screen.getByRole("button", { name: "Next" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(lastQuery().offset).toBe(100));
  });

  it("disables Next on the last page", async () => {
    m(api.scanFindings).mockResolvedValue(page(20, 20));
    renderIt();
    await screen.findAllByTestId("finding");
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("ignores an out-of-order stale response", async () => {
    let r1: (v: unknown) => void = () => {};
    m(api.scanFindings)
      .mockImplementationOnce(() => new Promise((r) => { r1 = r; }))
      .mockResolvedValueOnce({ items: [f({ title: "NEW" })], total: 1 });
    renderIt();
    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "low" } });
    expect(await screen.findByText("NEW")).toBeInTheDocument();
    await act(async () => r1({ items: [f({ title: "OLD" })], total: 1 }));
    expect(screen.queryByText("OLD")).not.toBeInTheDocument();
    expect(screen.getByText("NEW")).toBeInTheDocument();
  });

  it("shows an error", async () => {
    m(api.scanFindings).mockRejectedValue(new Error("boom"));
    renderIt();
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  });
});
