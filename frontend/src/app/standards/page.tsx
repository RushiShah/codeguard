"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { PackList } from "@/components/PackList";
import { RuleForm } from "@/components/RuleForm";
import { RuleTable } from "@/components/RuleTable";
import { Suggestions } from "@/components/Suggestions";
import { ApiError, api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { OrgRuleRef } from "@/components/RuleForm";
import type { Rule } from "@/lib/types";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function byEcosystemKey(a: Rule, b: Rule): number {
  return a.ecosystem.localeCompare(b.ecosystem) || a.key.localeCompare(b.key);
}

interface Loaded {
  /** The scope these rows were loaded for (null = organisation). */
  scope: string | null;
  rules: Rule[];
  /** Keys of the organisation's active rules (marks a project row as an override). */
  orgKeys: string[];
  /** Every active org rule's key and kind, shown or not (clash warnings in the form). */
  org: OrgRuleRef[];
}

/**
 * Project scope: the effective rules (org rules with this project's overrides applied), plus
 * - the project's own active rows the effective list leaves out (a disabled override, or one
 *   for an ecosystem the latest snapshot lacks), so they can be re-enabled or deleted, and
 * - org rules disabled at org level and not shadowed by an own row, so they can be enabled
 *   for this project through an override.
 */
async function loadRules(projectId: string | null): Promise<Loaded> {
  if (!projectId) {
    const rules = await api.rules({ status: "active" });
    return { scope: null, rules, orgKeys: rules.map((r) => r.key), org: rules.map(({ key, kind }) => ({ key, kind })) };
  }
  const [effective, own, org] = await Promise.all([
    api.rules({ projectId, include: "effective" }),
    api.rules({ projectId, status: "active" }),
    api.rules({ status: "active" }),
  ]);
  const seen = new Set(effective.map((r) => r.id));
  const ownKeys = new Set(own.map((r) => r.key));
  const extraOwn = own.filter((r) => !seen.has(r.id)).map((r) => ({ ...r, scope: "project" }));
  // Not filtered by ecosystem like the effective rows: the snapshot's detected ecosystems are
  // not exposed to the dashboard, so these rows are kept (an override for an ecosystem the
  // project lacks is harmless; it simply never matches).
  const disabledOrg = org
    .filter((r) => !r.enabled && !ownKeys.has(r.key) && !seen.has(r.id))
    .map((r) => ({ ...r, scope: "org" }));
  // An own row hidden from the effective list still shadows the org rule with its key.
  const kept = effective.filter((r) => r.scope !== "org" || !ownKeys.has(r.key));
  return {
    scope: projectId,
    rules: [...kept, ...extraOwn, ...disabledOrg].sort(byEcosystemKey),
    orgKeys: org.map((r) => r.key),
    org: org.map(({ key, kind }) => ({ key, kind })),
  };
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
  // After a scope switch the hook still holds the previous scope's rows: never show them.
  const loaded = rules.data && rules.data.scope === projectId ? rules.data : undefined;
  return (
    <div>
      <div className="page-head">
        <h1>Standards</h1>
        <ScopeSelector projectId={projectId} />
      </div>
      <PackList onAdopted={rules.reload} />

      {projectId && (
        <section data-testid="suggestions-slot" className="posting-slot">
          <h2>Suggestions</h2>
          <Suggestions key={projectId} projectId={projectId} onChanged={rules.reload} />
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
            Deleting a project override makes the project follow the organisation rule again; deleting a
            project rule removes it entirely.
          </p>
        )}
        <ErrorBox error={rules.error} />
        {loaded ? (
          <RuleTable
            key={projectId ?? "org"}
            rules={loaded.rules}
            orgKeys={loaded.orgKeys}
            projectId={projectId}
            onChanged={rules.reload}
          />
        ) : rules.loading ? (
          <p>Loading…</p>
        ) : null}
      </section>

      <RuleForm
        key={projectId ?? "org"}
        projectId={projectId}
        orgRules={loaded?.org}
        onCreated={rules.reload}
      />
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
