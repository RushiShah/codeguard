"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { PackList } from "@/components/PackList";
import { RuleForm } from "@/components/RuleForm";
import { RuleTable } from "@/components/RuleTable";
import { ApiError, api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { Rule } from "@/lib/types";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function byEcosystemKey(a: Rule, b: Rule): number {
  return a.ecosystem.localeCompare(b.ecosystem) || a.key.localeCompare(b.key);
}

/**
 * Project scope: the effective rules (org rules with this project's overrides applied), plus
 * the project's own active rows the effective list leaves out (a disabled override, or one for
 * an ecosystem the latest snapshot lacks), so they can still be re-enabled or deleted.
 */
async function loadRules(projectId: string | null): Promise<Rule[]> {
  if (!projectId) return api.rules({ status: "active" });
  const [effective, own] = await Promise.all([
    api.rules({ projectId, include: "effective" }),
    api.rules({ projectId, status: "active" }),
  ]);
  const seen = new Set(effective.map((r) => r.id));
  const shadowed = new Set(own.map((r) => r.key));
  const extra = own.filter((r) => !seen.has(r.id)).map((r) => ({ ...r, scope: "project" }));
  // An own row hidden from the effective list still shadows the org rule with its key.
  const kept = effective.filter((r) => r.scope !== "org" || !shadowed.has(r.key));
  return [...kept, ...extra].sort(byEcosystemKey);
}

function ScopeSelector({ projectId }: { projectId: string | null }) {
  const router = useRouter();
  const projects = useApi(api.projects, []);
  const list = projects.data ?? [];
  const known = projectId === null || list.some((p) => p.id === projectId);
  return (
    <label>
      Scope{" "}
      <select
        value={projectId ?? ""}
        onChange={(e) => router.push(e.target.value ? `/standards?project=${e.target.value}` : "/standards")}
      >
        <option value="">Organisation</option>
        {!known && projectId && <option value={projectId}>Project {projectId}</option>}
        {list.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
    </label>
  );
}

function StandardsView({ projectId }: { projectId: string | null }) {
  const rules = useApi(() => loadRules(projectId), [projectId]);
  return (
    <div>
      <div className="page-head">
        <h1>Standards</h1>
        <ScopeSelector projectId={projectId} />
      </div>
      <PackList onAdopted={rules.reload} />

      {/* Task 11: project suggestions (pack recommendations, AI rule drafts accept/reject) go here. */}
      {projectId && (
        <section data-testid="suggestions-slot" className="posting-slot">
          <h2>Suggestions</h2>
        </section>
      )}

      <section>
        <div className="page-head">
          <h2>{projectId ? "Rules that apply to this project" : "Organisation rules"}</h2>
          <button type="button" onClick={rules.reload}>
            Refresh
          </button>
        </div>
        {projectId && (
          <p className="muted">
            Changing an organisation rule here creates a project override (a copy for this project only).
            Deleting an override makes the project follow the organisation rule again.
          </p>
        )}
        <ErrorBox error={rules.error} />
        {rules.loading && !rules.data ? (
          <p>Loading…</p>
        ) : rules.data ? (
          <RuleTable rules={rules.data} projectId={projectId} onChanged={rules.reload} />
        ) : null}
      </section>

      <RuleForm key={projectId ?? "org"} projectId={projectId} onCreated={rules.reload} />
    </div>
  );
}

function Standards() {
  const params = useSearchParams();
  const raw = params.get("project");
  if (raw !== null && !UUID_RE.test(raw)) {
    return (
      <div>
        <h1>Standards</h1>
        <ErrorBox error={new ApiError(400, "Invalid project id in the address.")} />
        <Link href="/standards">Show organisation standards</Link>
      </div>
    );
  }
  return <StandardsView projectId={raw === null ? null : raw.toLowerCase()} />;
}

export default function StandardsPage() {
  return (
    <Suspense fallback={<p>Loading…</p>}>
      <Standards />
    </Suspense>
  );
}
