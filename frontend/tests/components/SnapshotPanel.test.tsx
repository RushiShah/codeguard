import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }), usePathname: () => "/projects" }));
vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: { snapshots: vi.fn(), uploadZip: vi.fn(), snapshotFromGithub: vi.fn(), createScan: vi.fn() },
  };
});

import { SnapshotPanel } from "@/components/SnapshotPanel";
import { ApiError, api } from "@/lib/api";
import type { Project, Snapshot } from "@/lib/types";

const P = "22222222-2222-2222-2222-222222222222";
const S1 = "44444444-4444-4444-4444-444444444444";
const S2 = "55555555-5555-5555-5555-555555555555";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;
function proj(o: Partial<Project> = {}): Project {
  return { id: P, name: "Proj", source_type: "zip", github_repo: null, privacy_mode: "full_ai", review_enabled: false, created_at: "2026-01-01", ...o } as Project;
}
function snap(o: Partial<Snapshot> = {}): Snapshot {
  return { id: S1, project_id: P, source_ref: "upload.zip", status: "ready", stack: {}, file_count: 12, total_bytes: 2048, created_at: "2026-02-03T00:00:00Z", ...o };
}
async function open() {
  fireEvent.click(screen.getByRole("button", { name: /snapshots/i }));
}
const file = () => new File(["x"], "a.zip", { type: "application/zip" });

describe("SnapshotPanel", () => {
  beforeEach(() => {
    Object.values(api).forEach((f) => m(f).mockReset());
    push.mockReset();
    m(api.snapshots).mockResolvedValue([snap()]);
  });

  it("is closed by default and makes no request until opened", async () => {
    render(<SnapshotPanel project={proj()} />);
    expect(api.snapshots).not.toHaveBeenCalled();
    expect(screen.queryByText("upload.zip")).toBeNull();
    await open();
    expect(await screen.findByText("upload.zip")).toBeInTheDocument();
    expect(api.snapshots).toHaveBeenCalledWith(P);
    expect(screen.getByText(/12 files/)).toBeInTheDocument();
  });

  it("shows loading, empty and error states", async () => {
    m(api.snapshots).mockResolvedValue([]);
    render(<SnapshotPanel project={proj()} />);
    await open();
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByText(/no snapshots yet/i)).toBeInTheDocument();
  });

  it("shows a load error", async () => {
    m(api.snapshots).mockRejectedValue(new ApiError(500, "db down"));
    render(<SnapshotPanel project={proj()} />);
    await open();
    expect(await screen.findByRole("alert")).toHaveTextContent("db down");
  });

  it("zip project shows upload control only; github shows ref control only", async () => {
    const { unmount } = render(<SnapshotPanel project={proj()} />);
    await open();
    const input = await screen.findByLabelText(/zip file/i);
    expect(input).toHaveAttribute("accept", ".zip,application/zip");
    expect(screen.queryByRole("button", { name: "Snapshot from GitHub" })).toBeNull();
    unmount();
    render(<SnapshotPanel project={proj({ source_type: "github" })} />);
    await open();
    expect(await screen.findByRole("button", { name: "Snapshot from GitHub" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Upload ZIP" })).toBeNull();
  });

  it("upload is disabled with no file; selecting does not upload; click uploads once and prepends", async () => {
    let resolve!: (s: Snapshot) => void;
    m(api.uploadZip).mockReturnValue(new Promise<Snapshot>((r) => (resolve = r)));
    render(<SnapshotPanel project={proj()} />);
    await open();
    await screen.findByText("upload.zip");
    const btn = screen.getByRole("button", { name: "Upload ZIP" });
    expect(btn).toBeDisabled();
    const f = file();
    const input = screen.getByLabelText(/zip file/i) as HTMLInputElement;
    fireEvent.change(input, { target: { files: [f] } });
    expect(api.uploadZip).not.toHaveBeenCalled();
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(api.uploadZip).toHaveBeenCalledTimes(1);
    expect(api.uploadZip).toHaveBeenCalledWith(P, f);
    expect(screen.getByRole("button", { name: "Uploading…" })).toBeDisabled();
    await act(async () => resolve(snap({ id: S2, source_ref: "new.zip" })));
    const rows = await screen.findAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("new.zip");
    expect(rows[1]).toHaveTextContent("upload.zip");
    expect(screen.getByRole("button", { name: "Upload ZIP" })).toBeDisabled();
  });

  it("upload error shows detail and keeps the list", async () => {
    m(api.uploadZip).mockRejectedValue(new ApiError(413, "Archive too large"));
    render(<SnapshotPanel project={proj()} />);
    await open();
    await screen.findByText("upload.zip");
    fireEvent.change(screen.getByLabelText(/zip file/i), { target: { files: [file()] } });
    fireEvent.click(screen.getByRole("button", { name: "Upload ZIP" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Archive too large");
    expect(screen.getByText("upload.zip")).toBeInTheDocument();
  });

  it("github snapshot passes optional ref and prepends", async () => {
    m(api.snapshotFromGithub).mockResolvedValue(snap({ id: S2, source_ref: "main@abc" }));
    render(<SnapshotPanel project={proj({ source_type: "github" })} />);
    await open();
    await screen.findByText("upload.zip");
    fireEvent.click(screen.getByRole("button", { name: "Snapshot from GitHub" }));
    expect(await screen.findByText("main@abc")).toBeInTheDocument();
    expect(api.snapshotFromGithub).toHaveBeenCalledWith(P, undefined);
    fireEvent.change(screen.getByLabelText(/ref/i), { target: { value: " dev " } });
    fireEvent.click(screen.getByRole("button", { name: "Snapshot from GitHub" }));
    await waitFor(() => expect(api.snapshotFromGithub).toHaveBeenLastCalledWith(P, "dev"));
  });

  it("Scan this snapshot creates a scan and navigates", async () => {
    m(api.createScan).mockResolvedValue({ id: "scan-1" });
    render(<SnapshotPanel project={proj()} />);
    await open();
    await screen.findByText("upload.zip");
    fireEvent.click(screen.getByRole("button", { name: "Scan this snapshot" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/scans/scan-1"));
    expect(api.createScan).toHaveBeenCalledWith(P, S1);
  });

  it("409 shows detail and a link to /scans", async () => {
    m(api.createScan).mockRejectedValue(new ApiError(409, "A scan is already running"));
    render(<SnapshotPanel project={proj()} />);
    await open();
    await screen.findByText("upload.zip");
    fireEvent.click(screen.getByRole("button", { name: "Scan this snapshot" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A scan is already running");
    expect(screen.getAllByRole("link", { name: /scans/i })[0]).toHaveAttribute("href", "/scans");
    expect(push).not.toHaveBeenCalled();
  });

  it("renders source_ref as text and links to Scans when snapshots exist", async () => {
    m(api.snapshots).mockResolvedValue([snap({ source_ref: "<script>alert(1)</script>" })]);
    const { container } = render(<SnapshotPanel project={proj()} />);
    await open();
    expect(await screen.findByText("<script>alert(1)</script>")).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByRole("link", { name: "Scans" })).toHaveAttribute("href", "/scans");
  });
});
