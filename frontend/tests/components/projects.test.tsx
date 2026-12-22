import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }), usePathname: () => "/projects" }));
vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: { projects: vi.fn(), createProject: vi.fn(), setReviewEnabled: vi.fn(), poll: vi.fn() },
  };
});

import ProjectsPage from "@/app/projects/page";
import { ApiError, api } from "@/lib/api";
import type { Project } from "@/lib/types";

const P = "22222222-2222-2222-2222-222222222222";
const Q = "33333333-3333-3333-3333-333333333333";
function proj(o: Partial<Project> = {}): Project {
  return {
    id: P, name: "Proj", source_type: "github", github_repo: "o/r", privacy_mode: "full_ai",
    review_enabled: true, created_at: "2026-01-01", ...o,
  };
}
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

async function fill(name: string, repo: string) {
  fireEvent.change(await screen.findByLabelText("Name"), { target: { value: name } });
  fireEvent.change(screen.getByLabelText("Repository (owner/repo)"), { target: { value: repo } });
}

describe("projects page", () => {
  beforeEach(() => {
    Object.values(api).forEach((f) => m(f).mockReset());
    m(api.projects).mockResolvedValue([proj()]);
  });

  it("lists projects with privacy badge, explanation and standards link", async () => {
    render(<ProjectsPage />);
    expect(await screen.findByText("Proj")).toBeInTheDocument();
    expect(screen.getByText("full_ai", { selector: ".badge" })).toBeInTheDocument();
    expect(screen.getByText(/code may be sent to the AI provider/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /standards/i })).toHaveAttribute("href", `/standards?project=${P}`);
  });

  it("shows empty state", async () => {
    m(api.projects).mockResolvedValue([]);
    render(<ProjectsPage />);
    expect(await screen.findByText(/no projects yet/i)).toBeInTheDocument();
  });

  it("creates a project and adds the row", async () => {
    m(api.createProject).mockResolvedValue(proj({ id: Q, name: "New", github_repo: "a/b", privacy_mode: "tools_only" }));
    render(<ProjectsPage />);
    await fill(" New ", "a/b");
    fireEvent.change(screen.getByLabelText("Privacy mode"), { target: { value: "tools_only" } });
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));
    expect(await screen.findByText("New")).toBeInTheDocument();
    expect(api.createProject).toHaveBeenCalledWith({
      name: "New", source_type: "github", github_repo: "a/b", privacy_mode: "tools_only",
    });
    expect(screen.getByText(/nothing leaves/i)).toBeInTheDocument();
  });

  it("defaults privacy mode to full_ai", async () => {
    m(api.createProject).mockResolvedValue(proj({ id: Q, name: "New" }));
    render(<ProjectsPage />);
    await fill("New", "a/b");
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));
    await waitFor(() => expect(api.createProject).toHaveBeenCalled());
    expect(m(api.createProject).mock.calls[0][0].privacy_mode).toBe("full_ai");
  });

  it.each(["a/../b", "a b/c", "abc", "a/b/c", "./x", "x/.."])("blocks invalid repo %s", async (repo) => {
    render(<ProjectsPage />);
    await fill("New", repo);
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));
    expect(await screen.findByText(/owner\/repo/i, { selector: ".field-error" })).toBeInTheDocument();
    expect(api.createProject).not.toHaveBeenCalled();
  });

  it("blocks empty name", async () => {
    render(<ProjectsPage />);
    await fill("   ", "a/b");
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));
    expect(await screen.findByText(/name is required/i)).toBeInTheDocument();
    expect(api.createProject).not.toHaveBeenCalled();
  });

  it("shows backend 4xx detail", async () => {
    m(api.createProject).mockRejectedValue(new ApiError(422, "Repo already added"));
    render(<ProjectsPage />);
    await fill("New", "a/b");
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Repo already added");
  });

  it("toggles review and reflects the response", async () => {
    m(api.setReviewEnabled).mockResolvedValue(proj({ review_enabled: false }));
    render(<ProjectsPage />);
    const box = await screen.findByRole("checkbox", { name: /review enabled: Proj/i });
    expect(box).toBeChecked();
    fireEvent.click(box);
    await waitFor(() => expect(box).not.toBeChecked());
    expect(api.setReviewEnabled).toHaveBeenCalledWith(P, false);
    expect(screen.queryByRole("button", { name: /poll now/i })).toBeDisabled();
  });

  it("zip projects have no toggle or poll", async () => {
    m(api.projects).mockResolvedValue([proj({ source_type: "zip", github_repo: null })]);
    render(<ProjectsPage />);
    await screen.findByText("Proj");
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: /poll now/i })).toBeNull();
  });

  it("poll disables while in flight then shows Queued", async () => {
    let resolve!: (v: unknown) => void;
    m(api.poll).mockReturnValue(new Promise((r) => { resolve = r; }));
    render(<ProjectsPage />);
    const btn = await screen.findByRole("button", { name: /poll now/i });
    fireEvent.click(btn);
    expect(btn).toBeDisabled();
    fireEvent.click(btn);
    expect(api.poll).toHaveBeenCalledTimes(1);
    resolve({ queued: true });
    expect(await screen.findByText("Queued")).toBeInTheDocument();
  });

  it("clears Queued on reload", async () => {
    m(api.poll).mockResolvedValue({ queued: true });
    render(<ProjectsPage />);
    fireEvent.click(await screen.findByRole("button", { name: /poll now/i }));
    await screen.findByText("Queued");
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByText("Queued")).toBeNull());
  });

  it("renders names as text, not HTML", async () => {
    m(api.projects).mockResolvedValue([proj({ name: "<img src=x onerror=alert(1)>" })]);
    const { container } = render(<ProjectsPage />);
    await screen.findByText("<img src=x onerror=alert(1)>");
    expect(container.querySelector("img")).toBeNull();
  });
});
