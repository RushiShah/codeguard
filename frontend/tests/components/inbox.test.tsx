import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { inbox: vi.fn(), projects: vi.fn(), poll: vi.fn() } };
});

import Home from "@/app/page";
import { ApiError, api } from "@/lib/api";
import type { InboxItem, Project } from "@/lib/types";

const A = "11111111-1111-1111-1111-111111111111";
const P = "22222222-2222-2222-2222-222222222222";

function item(o: Partial<InboxItem> = {}): InboxItem {
  return {
    pull_id: A, project_id: P, project_name: "Proj", number: 7, title: "Fix bug", author: "bob",
    draft: false, html_url: "https://github.com/o/r/pull/7", latest_head_sha: "abc",
    revision_id: null, revision_status: null, recommendation: null, risk_level: null,
    ai_status: null, has_draft: false, posted: false, ...o,
  };
}
function proj(o: Partial<Project> = {}): Project {
  return {
    id: P, name: "Proj", source_type: "github", github_repo: "o/r", privacy_mode: "full_ai",
    review_enabled: true, created_at: "2026-01-01", ...o,
  };
}
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

describe("inbox page", () => {
  beforeEach(() => {
    m(api.inbox).mockReset();
    m(api.projects).mockReset();
    m(api.poll).mockReset();
    m(api.projects).mockResolvedValue([proj()]);
  });

  it("renders rows in given order with links", async () => {
    const B = "33333333-3333-3333-3333-333333333333";
    m(api.inbox).mockResolvedValue([
      item({ title: "First", number: 1 }),
      item({ pull_id: B, title: "Second", number: 2, recommendation: "request_changes", risk_level: "high", has_draft: true, posted: true }),
    ]);
    render(<Home />);
    const links = await screen.findAllByRole("link", { name: /#\d/ });
    expect(links.map((l) => l.textContent)).toEqual(["#1 First", "#2 Second"]);
    expect(links[1]).toHaveAttribute("href", `/pulls/${B}`);
    expect(screen.getByText("Request changes")).toBeInTheDocument();
    expect(screen.getByText("Draft saved")).toBeInTheDocument();
    expect(screen.getByText("Posted")).toBeInTheDocument();
  });

  it("renders untrusted title as text only", async () => {
    m(api.inbox).mockResolvedValue([item({ title: "<img src=x onerror=alert(1)>" })]);
    const { container } = render(<Home />);
    expect(await screen.findByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });

  it("shows revision status when recommendation is null", async () => {
    m(api.inbox).mockResolvedValue([item({ revision_status: "ingesting" })]);
    render(<Home />);
    expect(await screen.findByText("ingesting")).toBeInTheDocument();
  });

  it("shows Not reviewed yet with no revision", async () => {
    m(api.inbox).mockResolvedValue([item()]);
    render(<Home />);
    expect(await screen.findByText("Not reviewed yet")).toBeInTheDocument();
  });

  it("only links html_url when it is a github url", async () => {
    m(api.inbox).mockResolvedValue([item({ html_url: "javascript:alert(1)" }), item({ pull_id: P, number: 9 })]);
    render(<Home />);
    await screen.findByText(/#7/);
    const ext = screen.getAllByRole("link", { name: "GitHub" });
    expect(ext).toHaveLength(1);
    expect(ext[0]).toHaveAttribute("href", "https://github.com/o/r/pull/7");
  });

  it("empty state with no projects", async () => {
    m(api.inbox).mockResolvedValue([]);
    m(api.projects).mockResolvedValue([]);
    render(<Home />);
    const link = await screen.findByRole("link", { name: /projects/i });
    expect(link).toHaveAttribute("href", "/projects");
  });

  it("empty state with projects but no PRs", async () => {
    m(api.inbox).mockResolvedValue([]);
    render(<Home />);
    expect(await screen.findByText("No open pull requests")).toBeInTheDocument();
  });

  it("poll button calls api.poll once and shows Queued", async () => {
    m(api.inbox).mockResolvedValue([item()]);
    m(api.poll).mockResolvedValue({ queued: true });
    render(<Home />);
    fireEvent.click(await screen.findByRole("button", { name: /poll now/i }));
    expect(await screen.findByText("Queued")).toBeInTheDocument();
    expect(api.poll).toHaveBeenCalledTimes(1);
    expect(api.poll).toHaveBeenCalledWith(P);
  });

  it("no poll button for zip or review-disabled projects", async () => {
    m(api.inbox).mockResolvedValue([item()]);
    m(api.projects).mockResolvedValue([proj({ source_type: "zip" }), proj({ id: A, review_enabled: false })]);
    render(<Home />);
    await screen.findByText(/#7/);
    expect(screen.queryByRole("button", { name: /poll now/i })).toBeNull();
  });

  it("renders ApiError in the alert box", async () => {
    m(api.inbox).mockRejectedValue(new ApiError(500, "boom"));
    render(<Home />);
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  });

  it("refresh reloads inbox", async () => {
    m(api.inbox).mockResolvedValue([item()]);
    render(<Home />);
    await screen.findByText(/#7/);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(api.inbox).toHaveBeenCalledTimes(2));
  });
});
