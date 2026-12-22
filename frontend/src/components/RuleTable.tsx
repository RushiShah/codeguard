"use client";

import { useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { SEVERITIES } from "@/components/RuleForm";
import { api } from "@/lib/api";
import type { Rule } from "@/lib/types";

type Change = { enabled?: boolean; severity?: string };

/**
 * Org scope (`projectId` null): every row is an organisation rule; changes use PATCH.
 * Project scope: organisation rows are changed through a project override (a copy that
 * shadows the org rule by key); the project's own rows use PATCH and can be deleted
 * (deleting an override makes the project follow the organisation rule again).
 */
export function RuleTable({
  rules,
  orgKeys = [],
  projectId,
  onChanged,
}: {
  rules: Rule[];
  orgKeys?: string[];
  projectId: string | null;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [confirming, setConfirming] = useState<string | undefined>(undefined);
  const [error, setError] = useState<Error | undefined>(undefined);

  const own = (r: Rule) => (projectId ? r.project_id === projectId : r.project_id === null);

  async function run(r: Rule, fn: () => Promise<unknown>) {
    if (busy[r.id]) return;
    setBusy((b) => ({ ...b, [r.id]: true }));
    setError(undefined);
    try {
      await fn();
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e : new Error("Request failed"));
    } finally {
      setBusy((b) => ({ ...b, [r.id]: false }));
    }
  }

  const change = (r: Rule, c: Change) =>
    run(r, () => (projectId && !own(r) ? api.override(projectId, { key: r.key, ...c }) : api.patchRule(r.id, c)));

  const remove = (r: Rule) =>
    run(r, async () => {
      setConfirming(undefined);
      await api.deleteRule(r.id);
    });

  if (rules.length === 0) {
    return (
      <>
        <ErrorBox error={error} />
        <p>No rules yet. Adopt a starter pack or create a rule below.</p>
      </>
    );
  }

  return (
    <div>
      <ErrorBox error={error} />
      <table className="inbox-table rule-table">
        <thead>
          <tr>
            <th>Key</th>
            <th>Title</th>
            <th>Kind</th>
            <th>Ecosystem</th>
            <th>Severity</th>
            <th>Enabled</th>
            {projectId && <th>Scope</th>}
            <th>Body</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {rules.map((r) => {
            const body = r.kind === "guidance" ? r.guidance : r.semgrep_yaml;
            // Effective rows carry `scope`; the project's own extra rows (e.g. disabled overrides) do not.
            const fromOrg = r.scope ? r.scope === "org" : !own(r);
            return (
              <tr key={r.id}>
                <td className="rule-key">{r.key}</td>
                <td className="rule-title">{r.title}</td>
                <td>{r.kind}</td>
                <td>{r.ecosystem}</td>
                <td>
                  <select
                    aria-label={`Severity: ${r.key}`}
                    value={r.severity}
                    disabled={busy[r.id]}
                    onChange={(e) => change(r, { severity: e.target.value })}
                  >
                    {!(SEVERITIES as readonly string[]).includes(r.severity) && (
                      <option value={r.severity}>{r.severity}</option>
                    )}
                    {SEVERITIES.map((s) => (
                      <option key={s} value={s}>
                        {s}
                      </option>
                    ))}
                  </select>
                </td>
                <td>
                  <input
                    type="checkbox"
                    aria-label={`Enabled: ${r.key}`}
                    checked={r.enabled}
                    disabled={busy[r.id]}
                    onChange={() => change(r, { enabled: !r.enabled })}
                  />
                </td>
                {projectId && (
                  <td>
                    <span className="marker">
                      {fromOrg ? "from organisation" : orgKeys.includes(r.key) ? "project override" : "project rule"}
                    </span>
                  </td>
                )}
                <td>
                  {body ? (
                    <details>
                      <summary>Show</summary>
                      <pre className="text-block">{body}</pre>
                    </details>
                  ) : null}
                </td>
                <td>
                  {own(r) &&
                    (confirming === r.id ? (
                      <span className="confirm-box">
                        <button
                          type="button"
                          aria-label={`Confirm delete ${r.key}`}
                          disabled={busy[r.id]}
                          onClick={() => remove(r)}
                        >
                          Confirm delete
                        </button>{" "}
                        <button type="button" onClick={() => setConfirming(undefined)}>
                          Cancel
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        aria-label={`Delete ${r.key}`}
                        disabled={busy[r.id]}
                        onClick={() => setConfirming(r.id)}
                      >
                        Delete
                      </button>
                    ))}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
