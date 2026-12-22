import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { findings: vi.fn() } };
});

import { Findings, PAGE_SIZE } from "@/components/Findings";
import { api } from "@/lib/api";
import type { Finding } from "@/lib/types";

const R = "44444444-4444-4444-4444-444444444444";
const XSS = "<script>alert(1)</script> [click](javascript:alert(1)) <img src=x onerror=alert(1)>";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

let n = 0;
function finding(o: Partial<Finding> = {}): Finding {
  n += 1;
  return {
    id: `f${n}`, tool: "semgrep", rule_id: "py.sql-injection", severity: "high", confidence: "high",
    source: "tool_confirmed", title: `Finding ${n}`, description: "desc", path: "app/db.py",
    start_line: 10, end_line: 12, snippet: "cur.execute(q)", why: "because", suggested_fix: "use params",
    in_diff: true, triage: null, triage_note: null, ...o,
  };
}

describe("Findings", () => {
  beforeEach(() => {
    m(api.findings).mockReset();
    n = 0;
  });

  it("renders untrusted AI/repo text literally with no script and no anchor", async () => {
    m(api.findings).mockResolvedValue({
      items: [
        finding({
          title: XSS, description: XSS, snippet: XSS, why: XSS, suggested_fix: XSS,
          triage: "unsure", triage_note: XSS, rule_id: XSS, path: "javascript:alert(1)",
        }),
      ],
      total: 1,
    });
    const { container } = render(<Findings revisionId={R} />);
    const card = await screen.findByTestId("finding");
    expect(within(card).getAllByText(XSS, { exact: false }).length).toBeGreaterThanOrEqual(5);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    const pres = Array.from(card.querySelectorAll("pre")).map((p) => p.textContent);
    expect(pres).toContain(XSS); // snippet and suggested fix in <pre>
    expect(pres.filter((t) => t === XSS)).toHaveLength(2);
  });

  it("shows badges, location, source label and why", async () => {
    m(api.findings).mockResolvedValue({
      items: [
        finding({ title: "Tool one", path: "a.py", start_line: 3 }),
        finding({ title: "AI one", source: "ai_suspected", severity: "medium", tool: "ai" }),
      ],
      total: 2,
    });
    render(<Findings revisionId={R} />);
    const cards = await screen.findAllByTestId("finding");
    expect(cards.map((c) => within(c).getByRole("heading").textContent)).toEqual(["Tool one", "AI one"]);
    expect(within(cards[0]).getByText("Tool-confirmed")).toBeInTheDocument();
    expect(within(cards[0]).getByText("a.py:3")).toBeInTheDocument();
    expect(within(cards[0]).getByText("high")).toBeInTheDocument();
    expect(within(cards[1]).getByText("AI-suspected")).toBeInTheDocument();
    expect(within(cards[1]).getByText("medium")).toBeInTheDocument();
  });

  it("default request is in-diff, first page", async () => {
    m(api.findings).mockResolvedValue({ items: [], total: 0 });
    render(<Findings revisionId={R} />);
    await waitFor(() =>
      expect(api.findings).toHaveBeenCalledWith(R, {
        inDiff: "true", severity: undefined, source: undefined, limit: PAGE_SIZE, offset: 0,
      }),
    );
  });

  it("zero findings shows a message", async () => {
    m(api.findings).mockResolvedValue({ items: [], total: 0 });
    render(<Findings revisionId={R} />);
    expect(await screen.findByText("No findings")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("likely_false_positive is shown, muted, never hidden", async () => {
    m(api.findings).mockResolvedValue({
      items: [finding({ title: "Maybe noise", triage: "likely_false_positive", triage_note: "test file" })],
      total: 1,
    });
    render(<Findings revisionId={R} />);
    const card = await screen.findByTestId("finding");
    expect(within(card).getByText("Maybe noise")).toBeVisible();
    expect(card).toHaveClass("muted");
    expect(within(card).getByText("Likely false positive")).toBeInTheDocument();
    expect(within(card).getByText("test file")).toBeInTheDocument();
  });

  it("Load more appends the next page", async () => {
    const first = Array.from({ length: 2 }, () => finding());
    const second = [finding({ title: "Third" })];
    m(api.findings)
      .mockResolvedValueOnce({ items: first, total: 3 })
      .mockResolvedValueOnce({ items: second, total: 3 });
    render(<Findings revisionId={R} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Third")).toBeInTheDocument();
    expect(screen.getAllByTestId("finding")).toHaveLength(3);
    expect(m(api.findings).mock.calls[1]).toEqual([
      R, { inDiff: "true", severity: undefined, source: undefined, limit: PAGE_SIZE, offset: 2 },
    ]);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("changing the severity filter calls api.findings with it and resets the offset", async () => {
    m(api.findings)
      .mockResolvedValueOnce({ items: [finding(), finding()], total: 5 })
      .mockResolvedValueOnce({ items: [finding()], total: 5 })
      .mockResolvedValueOnce({ items: [finding({ title: "Only high" })], total: 1 });
    render(<Findings revisionId={R} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getAllByTestId("finding")).toHaveLength(3));
    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "high" } });
    expect(await screen.findByText("Only high")).toBeInTheDocument();
    expect(screen.getAllByTestId("finding")).toHaveLength(1);
    expect(m(api.findings).mock.calls[2]).toEqual([
      R, { inDiff: "true", severity: "high", source: undefined, limit: PAGE_SIZE, offset: 0 },
    ]);
  });

  it("source and in-diff filters are passed through", async () => {
    m(api.findings).mockResolvedValue({ items: [], total: 0 });
    render(<Findings revisionId={R} />);
    await screen.findByText("No findings");
    fireEvent.change(screen.getByLabelText("Source"), { target: { value: "ai_suspected" } });
    await waitFor(() => expect(api.findings).toHaveBeenCalledTimes(2));
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "all" } });
    await waitFor(() => expect(api.findings).toHaveBeenCalledTimes(3));
    expect(m(api.findings).mock.calls[2]).toEqual([
      R, { inDiff: "all", severity: undefined, source: "ai_suspected", limit: PAGE_SIZE, offset: 0 },
    ]);
  });

  it("shows an error box on failure", async () => {
    const { ApiError } = await import("@/lib/api");
    m(api.findings).mockRejectedValue(new ApiError(500, "boom"));
    render(<Findings revisionId={R} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  });
});
