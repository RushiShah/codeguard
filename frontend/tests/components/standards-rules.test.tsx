import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ query: "", push: vi.fn() }));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  useRouter: () => ({ push: nav.push, replace: nav.push }),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: {
      projects: vi.fn(), packs: vi.fn(), adoptPack: vi.fn(), rules: vi.fn(), createRule: vi.fn(),
      patchRule: vi.fn(), deleteRule: vi.fn(), validateRule: vi.fn(), override: vi.fn(),
    },
  };
});

import StandardsPage from "@/app/standards/page";
import { RuleForm } from "@/components/RuleForm";
import { ApiError, api } from "@/lib/api";
import type { PackSummary, Project, Rule } from "@/lib/types";

const P = "22222222-2222-2222-2222-222222222222";
const R1 = "66666666-6666-6666-6666-666666666666";
const R2 = "77777777-7777-7777-7777-777777777777";
const XSS = "<script>x</script>";
const m = (f: unknown) => f as ReturnType<typeof vi.fn>;

function rule(o: Partial<Rule> = {}): Rule {
  return {
    id: R1, project_id: null, key: "no-print", title: "No print", kind: "executable", ecosystem: "python",
    severity: "medium", guidance: null, semgrep_yaml: "languages: [python]\npattern: print(...)\n",
    enabled: true, status: "active", origin: "pack", pack: "python-core", updated_at: "2026-12-20T10:00:00Z",
    scope: null, ...o,
  };
}
const PACK: PackSummary = {
  id: "python-core", ecosystem: "python", title: "Python core", description: "Basics",
  rule_count: 5, executable_count: 3,
};
const PROJ: Project = {
  id: P, name: "Proj", source_type: "github", github_repo: "o/r", privacy_mode: "full_ai",
  review_enabled: true, created_at: "2026-01-01",
};

function row(name: string) {
  return screen.getByText(name, { selector: "td" }).closest("tr") as HTMLElement;
}

describe("standards page", () => {
  beforeEach(() => {
    nav.query = "";
    nav.push.mockReset();
    Object.values(api).forEach((f) => m(f).mockReset());
    m(api.projects).mockResolvedValue([PROJ]);
    m(api.packs).mockResolvedValue([PACK]);
    m(api.rules).mockResolvedValue([rule()]);
  });

  it("lists packs and adopts only on click, showing counts", async () => {
    render(<StandardsPage />);
    expect(await screen.findByText("Python core")).toBeInTheDocument();
    expect(screen.getByText(/5 rules/)).toBeInTheDocument();
    expect(screen.getByText(/3 executable/)).toBeInTheDocument();
    expect(api.adoptPack).not.toHaveBeenCalled();
    m(api.adoptPack).mockResolvedValue({ created: 4, skipped: 1 });
    const btn = screen.getByRole("button", { name: "Adopt Python core" });
    fireEvent.click(btn);
    expect(btn).toBeDisabled();
    expect(await screen.findByText(/created 4, skipped 1/i)).toBeInTheDocument();
    expect(api.adoptPack).toHaveBeenCalledWith("python-core");
    expect(api.adoptPack).toHaveBeenCalledTimes(1);
  });

  it("shows the adopt 409 detail", async () => {
    m(api.adoptPack).mockRejectedValue(new ApiError(409, "adopt in progress"));
    render(<StandardsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Adopt Python core" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("adopt in progress");
  });

  it("org scope lists active org rules and patches severity", async () => {
    m(api.patchRule).mockResolvedValue(rule({ severity: "high" }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(api.rules).toHaveBeenCalledWith({ status: "active" });
    fireEvent.change(within(row("no-print")).getByLabelText("Severity: no-print"), { target: { value: "high" } });
    await waitFor(() => expect(api.patchRule).toHaveBeenCalledWith(R1, { severity: "high" }));
    expect(api.override).not.toHaveBeenCalled();
  });

  it("org scope toggles enabled with patchRule", async () => {
    m(api.patchRule).mockResolvedValue(rule({ enabled: false }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    await waitFor(() => expect(api.patchRule).toHaveBeenCalledWith(R1, { enabled: false }));
  });

  it("delete requires confirmation", async () => {
    m(api.deleteRule).mockResolvedValue(undefined);
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.click(screen.getByRole("button", { name: "Delete no-print" }));
    expect(api.deleteRule).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("button", { name: "Confirm delete no-print" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete no-print" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm delete no-print" }));
    await waitFor(() => expect(api.deleteRule).toHaveBeenCalledWith(R1));
  });

  it("renders a script title literally", async () => {
    m(api.rules).mockResolvedValue([rule({ title: XSS, guidance: XSS })]);
    const { container } = render(<StandardsPage />);
    expect(await screen.findByText(XSS, { selector: "td" })).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
  });

  it("project scope lists effective rules with markers", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(async (q: { include?: string }) =>
      q.include === "effective"
        ? [rule({ scope: "org" }), rule({ id: R2, key: "proj-rule", title: "Mine", project_id: P, scope: "project" })]
        : [rule({ id: R2, key: "proj-rule", title: "Mine", project_id: P })],
    );
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(api.rules).toHaveBeenCalledWith({ projectId: P, include: "effective" });
    expect(within(row("no-print")).getByText("from organisation")).toBeInTheDocument();
    expect(within(row("proj-rule")).getByText("project override")).toBeInTheDocument();
  });

  it("project scope keeps disabled project overrides visible so they can be re-enabled", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(async (q: { include?: string }) =>
      q.include === "effective" ? [] : [rule({ id: R2, project_id: P, enabled: false })],
    );
    m(api.patchRule).mockResolvedValue(rule({ id: R2, project_id: P, enabled: true }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(within(row("no-print")).getByText("project override")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    await waitFor(() => expect(api.patchRule).toHaveBeenCalledWith(R2, { enabled: true }));
  });

  it("project scope change on an org rule sends override with the key", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(async (q: { include?: string }) =>
      q.include === "effective" ? [rule({ scope: "org" })] : [],
    );
    m(api.override).mockResolvedValue(rule({ id: R2, project_id: P, severity: "low" }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(screen.queryByRole("button", { name: "Delete no-print" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Severity: no-print"), { target: { value: "low" } });
    await waitFor(() => expect(api.override).toHaveBeenCalledWith(P, { key: "no-print", severity: "low" }));
    expect(api.patchRule).not.toHaveBeenCalled();
  });

  it("project scope override 409 shows the detail", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(async (q: { include?: string }) =>
      q.include === "effective" ? [rule({ scope: "org" })] : [],
    );
    m(api.override).mockRejectedValue(new ApiError(409, "rule is not active"));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    expect(await screen.findByText("rule is not active")).toBeInTheDocument();
    expect(api.override).toHaveBeenCalledWith(P, { key: "no-print", enabled: false });
  });

  it("invalid project param shows an error and calls no rules endpoint", async () => {
    nav.query = "project=../../etc";
    render(<StandardsPage />);
    expect(await screen.findByText(/invalid project/i)).toBeInTheDocument();
    expect(api.rules).not.toHaveBeenCalled();
  });

  it("has a marked suggestions slot (Task 11)", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockResolvedValue([]);
    render(<StandardsPage />);
    expect(await screen.findByTestId("suggestions-slot")).toBeInTheDocument();
  });
});

describe("rule form", () => {
  beforeEach(() => {
    Object.values(api).forEach((f) => m(f).mockReset());
  });

  function fillBasics(key = "no-eval", title = "No eval") {
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: key } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: title } });
  }

  it.each([
    ["key", "a".repeat(65)],
    ["title", "t".repeat(121)],
  ])("blocks over-limit %s and sends nothing", async (field, value) => {
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(field === "key" ? "Key" : "Title"), { target: { value } });
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    expect(await screen.findAllByText(/too long|at most/i)).not.toHaveLength(0);
    expect(api.createRule).not.toHaveBeenCalled();
    expect(api.validateRule).not.toHaveBeenCalled();
  });

  it("blocks over-limit YAML and guidance", async () => {
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "y".repeat(8001) } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    expect(await screen.findByText(/at most 8000/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "guidance" } });
    fireEvent.change(screen.getByLabelText(/Guidance/), { target: { value: "g".repeat(1501) } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    expect(await screen.findByText(/at most 1500/i)).toBeInTheDocument();
    expect(api.createRule).not.toHaveBeenCalled();
  });

  it("rejects keys that do not match the backend pattern", async () => {
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics("Bad Key");
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    expect(await screen.findByText(/3-64 characters/)).toBeInTheDocument();
    expect(api.createRule).not.toHaveBeenCalled();
  });

  it("validate shows the canonical YAML literally", async () => {
    m(api.validateRule).mockResolvedValue({ ok: true, canonical_yaml: "rules:\n- id: standards.no-eval\n  message: <b>x</b>\n" });
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "languages: [python]\npattern: eval(...)" } });
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    const pre = await screen.findByTestId("canonical-yaml");
    expect(pre.tagName).toBe("PRE");
    expect(pre.textContent).toContain("message: <b>x</b>");
    expect(api.validateRule).toHaveBeenCalledWith({
      kind: "executable", key: "no-eval", title: "No eval", ecosystem: "python", severity: "medium",
      semgrep_yaml: "languages: [python]\npattern: eval(...)",
    });
  });

  it("validate shows the backend error text", async () => {
    m(api.validateRule).mockRejectedValue(new ApiError(422, "Semgrep rule uses a key that is not allowed."));
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "fix: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Semgrep rule uses a key that is not allowed.");
    expect(screen.queryByTestId("canonical-yaml")).not.toBeInTheDocument();
  });

  it("creates a project guidance rule with project_id", async () => {
    const onCreated = vi.fn();
    m(api.createRule).mockResolvedValue(rule({ kind: "guidance" }));
    render(<RuleForm projectId={P} onCreated={onCreated} />);
    fillBasics("use-logging", " Use logging ");
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "guidance" } });
    fireEvent.change(screen.getByLabelText("Ecosystem"), { target: { value: "js_ts" } });
    fireEvent.change(screen.getByLabelText(/Guidance/), { target: { value: "Prefer the logger." } });
    const btn = screen.getByRole("button", { name: "Create rule" });
    fireEvent.click(btn);
    expect(btn).toBeDisabled();
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(api.createRule).toHaveBeenCalledWith({
      project_id: P, key: "use-logging", title: "Use logging", kind: "guidance", ecosystem: "js_ts",
      severity: "medium", guidance: "Prefer the logger.", semgrep_yaml: null,
    });
  });

  it("create 409 shows the detail", async () => {
    m(api.createRule).mockRejectedValue(new ApiError(409, "key exists"));
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("key exists");
  });
});
