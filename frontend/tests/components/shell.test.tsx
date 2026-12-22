import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const navigate = vi.fn();
let pathname = "/";
vi.mock("next/navigation", () => ({ usePathname: () => pathname, useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/nav", async () => {
  const actual = await vi.importActual<typeof import("@/lib/nav")>("@/lib/nav");
  return { ...actual, navigate: (u: string) => navigate(u) };
});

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
  beforeEach(() => {
    navigate.mockReset();
    pathname = "/";
  });
  afterEach(() => vi.unstubAllGlobals());

  it("has nav links and children", () => {
    render(<Shell><p>content</p></Shell>);
    expect(screen.getByRole("link", { name: "Inbox" })).toHaveAttribute("href", "/");
    expect(screen.getByRole("link", { name: "Projects" })).toHaveAttribute("href", "/projects");
    expect(screen.getByRole("link", { name: "Standards" })).toHaveAttribute("href", "/standards");
    expect(screen.getByText("content")).toBeInTheDocument();
  });

  it("shows a Scans link, marked current on /scans paths only", () => {
    pathname = "/scans/abc";
    render(<Shell>x</Shell>);
    const scans = screen.getByRole("link", { name: "Scans" });
    expect(scans).toHaveAttribute("href", "/scans");
    expect(scans).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Inbox" })).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: "Projects" })).not.toHaveAttribute("aria-current");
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

  it("shows an error and does not navigate if logout fetch fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("x")));
    render(<Shell>x</Shell>);
    fireEvent.click(screen.getByRole("button", { name: /sign out/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign out failed");
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /sign out/i })).not.toBeDisabled();
  });

  it.each([403, 500])("shows an error and does not navigate on logout status %i", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status })));
    render(<Shell>x</Shell>);
    fireEvent.click(screen.getByRole("button", { name: /sign out/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("your session may still be active");
    expect(navigate).not.toHaveBeenCalled();
  });
});
