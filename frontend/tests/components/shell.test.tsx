import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const navigate = vi.fn();
vi.mock("@/lib/nav", () => ({ navigate: (u: string) => navigate(u) }));

import { Badge } from "@/components/Badge";
import { ErrorBox } from "@/components/ErrorBox";
import { Shell } from "@/components/Shell";
import { ApiError } from "@/lib/api";

describe("Badge", () => {
  it("maps known recommendations to labels", () => {
    const { rerender } = render(<Badge kind="recommendation" value="request_changes" />);
    expect(screen.getByText("Request changes")).toBeInTheDocument();
    rerender(<Badge kind="recommendation" value="review_carefully" />);
    expect(screen.getByText("Review carefully")).toBeInTheDocument();
    rerender(<Badge kind="recommendation" value="no_blocking_issues_found" />);
    expect(screen.getByText("No blocking issues found")).toBeInTheDocument();
  });
  it("maps severity to a class", () => {
    render(<Badge kind="severity" value="critical" />);
    expect(screen.getByText("critical")).toHaveClass("badge", "badge-critical");
  });
  it("renders unknown values as inert text with neutral class", () => {
    const { container } = render(<Badge kind="status" value={"<img src=x onerror=alert(1)>"} />);
    expect(container.querySelector("img")).toBeNull();
    const el = screen.getByText("<img src=x onerror=alert(1)>");
    expect(el).toHaveClass("badge", "badge-neutral");
  });
  it("does not resolve prototype keys", () => {
    render(<Badge kind="status" value="constructor" />);
    expect(screen.getByText("constructor")).toHaveClass("badge-neutral");
  });
});

describe("ErrorBox", () => {
  it("renders nothing without error", () => {
    const { container } = render(<ErrorBox error={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });
  it("shows ApiError detail in an alert", () => {
    render(<ErrorBox error={new ApiError(500, "boom")} />);
    expect(screen.getByRole("alert")).toHaveTextContent("boom");
  });
});

describe("Shell", () => {
  beforeEach(() => navigate.mockReset());
  afterEach(() => vi.unstubAllGlobals());

  it("has nav links and children", () => {
    render(<Shell><p>content</p></Shell>);
    expect(screen.getByRole("link", { name: "Inbox" })).toHaveAttribute("href", "/");
    expect(screen.getByRole("link", { name: "Projects" })).toHaveAttribute("href", "/projects");
    expect(screen.getByRole("link", { name: "Standards" })).toHaveAttribute("href", "/standards");
    expect(screen.getByText("content")).toBeInTheDocument();
  });

  it("sign out posts logout with csrf header then navigates to /login", async () => {
    const f = vi.fn().mockResolvedValue(new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    render(<Shell>x</Shell>);
    fireEvent.click(screen.getByRole("button", { name: /sign out/i }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/login"));
    const [url, init] = f.mock.calls[0];
    expect(url).toBe("/api/auth/logout");
    expect(init.method).toBe("POST");
    expect(init.headers["x-cg-csrf"]).toBe("1");
  });

  it("navigates to /login even if logout fetch fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("x")));
    render(<Shell>x</Shell>);
    fireEvent.click(screen.getByRole("button", { name: /sign out/i }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/login"));
  });
});
