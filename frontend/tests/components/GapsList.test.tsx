import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { GapsList } from "@/components/GapsList";
import type { ScanGap } from "@/lib/types";

const gap = (o: Partial<ScanGap> = {}): ScanGap => ({
  kind: "file_too_large", count: 3, detail: "Files over 1 MB were skipped", examples: ["a.py", "b.py"], ...o,
});

describe("GapsList", () => {
  it("shows 'No gaps recorded' only for a ready scan with no gaps", () => {
    const { rerender } = render(<GapsList gaps={[]} ready />);
    expect(screen.getByText("No gaps recorded")).toBeInTheDocument();
    rerender(<GapsList gaps={[]} ready={false} />);
    expect(screen.queryByText("No gaps recorded")).not.toBeInTheDocument();
  });

  it("lists kind label, count, detail and at most 5 examples", () => {
    render(
      <GapsList
        ready
        gaps={[gap({ examples: ["p1", "p2", "p3", "p4", "p5", "p6", "p7"] }), gap({ kind: "weird_kind", count: 1, detail: "d2", examples: [] })]}
      />,
    );
    expect(screen.getByText("Files too large to scan")).toBeInTheDocument();
    expect(screen.getByText("weird_kind")).toBeInTheDocument();
    expect(screen.getByText("3")).toBeInTheDocument();
    expect(screen.getByText("Files over 1 MB were skipped")).toBeInTheDocument();
    for (const p of ["p1", "p2", "p3", "p4", "p5"]) expect(screen.getByText(p)).toBeInTheDocument();
    expect(screen.queryByText("p6")).not.toBeInTheDocument();
    expect(screen.queryByText("No gaps recorded")).not.toBeInTheDocument();
  });

  it("renders hostile detail and paths as text", () => {
    const { container } = render(
      <GapsList ready gaps={[gap({ detail: "<img src=x onerror=alert(1)>", examples: ["a`b|c</pre><script>x</script>"] })]} />,
    );
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(screen.getByText("a`b|c</pre><script>x</script>")).toBeInTheDocument();
    expect(container.querySelector("img, script")).toBeNull();
  });
});
