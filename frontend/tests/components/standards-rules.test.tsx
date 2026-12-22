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
      recommendations: vi.fn(), suggest: vi.fn(), acceptRule: vi.fn(), rejectRule: vi.fn(),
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
const R3 = "99999999-9999-9999-9999-999999999999";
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

/** Project scope issues three list calls: effective, the project's own rows, the org rows. */
function projectRules({ effective, own = [], org = [] }: { effective: Rule[]; own?: Rule[]; org?: Rule[] }) {
  m(api.rules).mockImplementation(async (q: { include?: string; projectId?: string; status?: string }) =>
    q.status === "suggested" ? [] : q.include === "effective" ? effective : q.projectId ? own : org,
  );
}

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
    m(api.rules).mockImplementation(async (q: { status?: string } = {}) => (q.status === "suggested" ? [] : [rule()]));
    m(api.recommendations).mockResolvedValue([]);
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
    const ORG3 = "88888888-8888-8888-8888-888888888888";
    projectRules({
      effective: [
        rule({ scope: "org" }),
        rule({ id: R2, key: "proj-rule", title: "Mine", project_id: P, scope: "project" }),
        rule({ id: R3, key: "shadow", title: "Shadow", project_id: P, scope: "project" }),
      ],
      own: [
        rule({ id: R2, key: "proj-rule", title: "Mine", project_id: P }),
        rule({ id: R3, key: "shadow", title: "Shadow", project_id: P }),
      ],
      org: [rule(), rule({ id: ORG3, key: "shadow", title: "Org shadow" })],
    });
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(api.rules).toHaveBeenCalledWith({ projectId: P, include: "effective" });
    expect(within(row("no-print")).getByText("from organisation")).toBeInTheDocument();
    expect(within(row("shadow")).getByText("project override")).toBeInTheDocument();
    expect(within(row("proj-rule")).getByText("project rule")).toBeInTheDocument();
    expect(screen.queryByText("Org shadow", { selector: "td" })).not.toBeInTheDocument();
    expect(screen.getByText(/deleting a project rule removes it entirely/i)).toBeInTheDocument();
  });

  it("project scope keeps disabled project overrides visible so they can be re-enabled", async () => {
    nav.query = `project=${P}`;
    projectRules({ effective: [], own: [rule({ id: R2, project_id: P, enabled: false })], org: [rule()] });
    m(api.patchRule).mockResolvedValue(rule({ id: R2, project_id: P, enabled: true }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(within(row("no-print")).getByText("project override")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    await waitFor(() => expect(api.patchRule).toHaveBeenCalledWith(R2, { enabled: true }));
  });

  it("project scope lists org rules disabled at org level so they can be enabled per project", async () => {
    nav.query = `project=${P}`;
    projectRules({
      effective: [],
      own: [rule({ id: R2, key: "own-off", project_id: P, enabled: false })],
      org: [rule({ enabled: false }), rule({ id: R3, key: "own-off", title: "Org copy", enabled: false })],
    });
    m(api.override).mockResolvedValue(rule({ id: R2, project_id: P }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(within(row("no-print")).getByText("from organisation")).toBeInTheDocument();
    expect(screen.queryByText("Org copy", { selector: "td" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    await waitFor(() => expect(api.override).toHaveBeenCalledWith(P, { key: "no-print", enabled: true }));
  });

  it("project scope change on an org rule sends override with the key", async () => {
    nav.query = `project=${P}`;
    projectRules({ effective: [rule({ scope: "org" })], org: [rule()] });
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
    projectRules({ effective: [rule({ scope: "org" })], org: [rule()] });
    m(api.override).mockRejectedValue(new ApiError(409, "rule is not active"));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.click(screen.getByLabelText("Enabled: no-print"));
    expect(await screen.findByText("rule is not active")).toBeInTheDocument();
    expect(api.override).toHaveBeenCalledWith(P, { key: "no-print", enabled: false });
  });

  it("reloads the rules after patch, delete and adopt", async () => {
    m(api.patchRule).mockResolvedValue(rule({ severity: "high" }));
    m(api.deleteRule).mockResolvedValue(undefined);
    m(api.adoptPack).mockResolvedValue({ created: 1, skipped: 0 });
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(api.rules).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByLabelText("Severity: no-print"), { target: { value: "high" } });
    await waitFor(() => expect(api.rules).toHaveBeenCalledTimes(2));
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.click(await screen.findByRole("button", { name: "Delete no-print" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm delete no-print" }));
    await waitFor(() => expect(api.rules).toHaveBeenCalledTimes(3));
    fireEvent.click(screen.getByRole("button", { name: "Adopt Python core" }));
    await waitFor(() => expect(api.rules).toHaveBeenCalledTimes(4));
  });

  it("does not show the previous scope's rows while the new scope loads", async () => {
    const view = render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(() => new Promise(() => {}));
    view.rerender(<StandardsPage />);
    await waitFor(() => expect(api.rules).toHaveBeenCalledWith({ projectId: P, include: "effective" }));
    expect(screen.queryByText("no-print", { selector: "td" })).not.toBeInTheDocument();
    expect(screen.getAllByText("Loading…").length).toBeGreaterThan(0);
  });

  it("warns on an org key clash in project scope and requires a second confirm", async () => {
    nav.query = `project=${P}`;
    projectRules({ effective: [rule({ scope: "org" })], org: [rule()] });
    m(api.createRule).mockResolvedValue(rule({ id: R2, project_id: P, kind: "guidance" }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "no-print" } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Softer" } });
    expect(screen.getByText(/this key exists in the organisation; your rule will replace it for this project/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "guidance" } });
    fireEvent.change(screen.getByLabelText(/Guidance/), { target: { value: "Prefer logging." } });
    expect(screen.getByText(/removes the tool-confirmed check for this project/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    expect(api.createRule).not.toHaveBeenCalled();
    // decline
    fireEvent.click(screen.getByRole("button", { name: "Cancel create" }));
    expect(screen.queryByRole("button", { name: "Confirm replace" })).not.toBeInTheDocument();
    expect(api.createRule).not.toHaveBeenCalled();
    // confirm
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm replace" }));
    await waitFor(() => expect(api.createRule).toHaveBeenCalledTimes(1));
    expect(m(api.createRule).mock.calls[0][0]).toMatchObject({ project_id: P, key: "no-print", kind: "guidance" });
  });

  it("while confirming, a form submit, Enter or another Create click never sends", async () => {
    nav.query = `project=${P}`;
    projectRules({ effective: [rule({ scope: "org" })], org: [rule()] });
    m(api.createRule).mockResolvedValue(rule({ id: R2, project_id: P }));
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "no-print" } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Mine" } });
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    const createBtn = screen.getByRole("button", { name: "Create rule" });
    fireEvent.click(createBtn);
    expect(screen.getByRole("button", { name: "Confirm replace" })).toBeInTheDocument();
    expect(createBtn).toBeDisabled();
    const form = createBtn.closest("form") as HTMLFormElement;
    fireEvent.submit(form);
    fireEvent.keyDown(screen.getByLabelText("Title"), { key: "Enter", code: "Enter" });
    fireEvent.submit(form);
    fireEvent.click(createBtn);
    await new Promise((r) => setTimeout(r, 20));
    expect(api.createRule).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Confirm replace" }));
    await waitFor(() => expect(api.createRule).toHaveBeenCalledTimes(1));
  });

  it("warns about an org rule hidden from the list (e.g. by the ecosystem filter)", async () => {
    nav.query = `project=${P}`;
    projectRules({
      effective: [rule({ scope: "org" })],
      org: [rule(), rule({ id: R3, key: "dart-only", ecosystem: "dart", kind: "executable" })],
    });
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    expect(screen.queryByText("dart-only", { selector: "td" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "dart-only" } });
    expect(screen.getByText(/this key exists in the organisation/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "guidance" } });
    expect(screen.getByText(/removes the tool-confirmed check/i)).toBeInTheDocument();
  });

  it("project scope: Create is disabled until the org rules have loaded", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockImplementation(() => new Promise(() => {}));
    render(<StandardsPage />);
    await waitFor(() => expect(api.rules).toHaveBeenCalled());
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "no-print" } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Mine" } });
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    const btn = screen.getByRole("button", { name: "Create rule" });
    expect(btn).toBeDisabled();
    fireEvent.submit(btn.closest("form") as HTMLFormElement);
    await new Promise((r) => setTimeout(r, 20));
    expect(api.createRule).not.toHaveBeenCalled();
  });

  it("no clash warning without a matching key or in org scope", async () => {
    nav.query = `project=${P}`;
    projectRules({ effective: [rule({ scope: "org" })], org: [rule()] });
    m(api.createRule).mockResolvedValue(rule({ id: R2, project_id: P }));
    const view = render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "other-key" } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Other" } });
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    expect(screen.queryByText(/this key exists in the organisation/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    await waitFor(() => expect(api.createRule).toHaveBeenCalledTimes(1));
    view.unmount();

    nav.query = "";
    m(api.rules).mockReset();
    m(api.rules).mockResolvedValue([rule()]);
    render(<StandardsPage />);
    await screen.findByText("no-print", { selector: "td" });
    fireEvent.change(screen.getByLabelText("Key"), { target: { value: "no-print" } });
    expect(screen.queryByText(/this key exists in the organisation/i)).not.toBeInTheDocument();
  });

  it("invalid project param shows an error and calls no rules endpoint", async () => {
    nav.query = "project=../../etc";
    render(<StandardsPage />);
    expect(await screen.findByText(/invalid project/i)).toBeInTheDocument();
    expect(api.rules).not.toHaveBeenCalled();
  });

  it("shows suggestions in project scope only", async () => {
    nav.query = `project=${P}`;
    m(api.rules).mockResolvedValue([]);
    const { unmount } = render(<StandardsPage />);
    const slot = await screen.findByTestId("suggestions-slot");
    expect(await within(slot).findByRole("button", { name: "Draft rules from this codebase" })).toBeInTheDocument();
    await waitFor(() => expect(api.recommendations).toHaveBeenCalledWith(P));
    expect(api.rules).toHaveBeenCalledWith({ projectId: P, status: "suggested" });
    unmount();
    m(api.recommendations).mockClear();
    nav.query = "";
    render(<StandardsPage />);
    await screen.findByText("Organisation rules");
    expect(screen.queryByTestId("suggestions-slot")).toBeNull();
    expect(api.recommendations).not.toHaveBeenCalled();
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
    render(<RuleForm projectId={P} orgRules={[]} onCreated={onCreated} />);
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

  it("org-scope create omits project_id and sends guidance null for executable", async () => {
    m(api.createRule).mockResolvedValue(rule());
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    await waitFor(() => expect(api.createRule).toHaveBeenCalled());
    const body = m(api.createRule).mock.calls[0][0];
    expect(body).not.toHaveProperty("project_id");
    expect(body).toMatchObject({ kind: "executable", guidance: null, semgrep_yaml: "pattern: x" });
  });

  it("disables all inputs while a create is in flight", async () => {
    m(api.createRule).mockImplementation(() => new Promise(() => {}));
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    await waitFor(() => expect(screen.getByLabelText("Key")).toBeDisabled());
    expect(screen.getByLabelText("Title")).toBeDisabled();
    expect(screen.getByLabelText(/Semgrep YAML/)).toBeDisabled();
    expect(screen.getByLabelText("Kind")).toBeDisabled();
  });

  it("validate of a guidance rule says valid, and the result clears on edit", async () => {
    m(api.validateRule).mockResolvedValue({ ok: true, canonical_yaml: null });
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics();
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "guidance" } });
    fireEvent.change(screen.getByLabelText(/Guidance/), { target: { value: "Be nice." } });
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    expect(await screen.findByText("Valid guidance rule.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Guidance/), { target: { value: "Be nicer." } });
    expect(screen.queryByText("Valid guidance rule.")).not.toBeInTheDocument();
  });

  it("checks the title limit on the trimmed value", async () => {
    m(api.createRule).mockResolvedValue(rule());
    render(<RuleForm projectId={null} onCreated={() => {}} />);
    fillBasics("no-eval", `  ${"t".repeat(120)}  `);
    fireEvent.change(screen.getByLabelText(/Semgrep YAML/), { target: { value: "pattern: x" } });
    fireEvent.click(screen.getByRole("button", { name: "Create rule" }));
    await waitFor(() => expect(api.createRule).toHaveBeenCalled());
    expect(m(api.createRule).mock.calls[0][0].title).toBe("t".repeat(120));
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
