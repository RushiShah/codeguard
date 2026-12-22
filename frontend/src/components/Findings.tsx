"use client";

import { useEffect, useRef, useState } from "react";
import { Badge } from "./Badge";
import { ErrorBox } from "./ErrorBox";
import { ApiError, api } from "@/lib/api";
import type { Finding } from "@/lib/types";

export const PAGE_SIZE = 50;

export const SEVERITIES = ["critical", "high", "medium", "low", "info"];
export const SOURCE_LABEL: Record<string, string> = {
  tool_confirmed: "Tool-confirmed",
  ai_suspected: "AI-suspected",
};
export const TRIAGE_LABEL: Record<string, string> = {
  confirmed: "Triage: confirmed",
  likely_false_positive: "Likely false positive",
  unsure: "Triage: unsure",
};

type InDiff = "true" | "all";

interface Filters {
  inDiff: InDiff;
  severity: string;
  source: string;
}

export function label(map: Record<string, string>, value: string): string {
  return Object.hasOwn(map, value) ? map[value] : value;
}

export function SourceBadge({ source }: { source: string }) {
  return <span className={`source source-${source === "ai_suspected" ? "ai" : "tool"}`}>{label(SOURCE_LABEL, source)}</span>;
}

export function TriageBadge({ triage }: { triage: string }) {
  return (
    <span className={`triage${triage === "likely_false_positive" ? " triage-muted" : ""}`}>{label(TRIAGE_LABEL, triage)}</span>
  );
}

/**
 * All finding text (title, description, snippet, why, fix, triage note, rule id, path)
 * is untrusted AI/repo content: it is rendered only as React text nodes or inside <pre>.
 */
function FindingCard({ f }: { f: Finding }) {
  const falsePositive = f.triage === "likely_false_positive";
  return (
    <article data-testid="finding" className={`finding${falsePositive ? " muted" : ""}`}>
      <div className="finding-meta">
        <Badge kind="severity" value={f.severity} />{" "}
        <SourceBadge source={f.source} />{" "}
        <code className="finding-loc">{`${f.path}:${f.start_line}`}</code>{" "}
        <span className="muted">
          {f.tool} · {f.rule_id}
        </span>
        {f.triage && (
          <>
            {" "}
            <TriageBadge triage={f.triage} />
          </>
        )}
      </div>
      <h4 className="finding-title">{f.title}</h4>
      {f.description && <p>{f.description}</p>}
      {f.snippet && <pre className="snippet">{f.snippet}</pre>}
      {f.why && (
        <p>
          <strong>Why: </strong>
          {f.why}
        </p>
      )}
      {f.suggested_fix && (
        <div>
          <strong>Suggested fix</strong>
          <pre className="snippet">{f.suggested_fix}</pre>
        </div>
      )}
      {f.triage_note && <p className="triage-note">{f.triage_note}</p>}
    </article>
  );
}

function groupKey(f: Finding): string {
  return `${f.in_diff ? "In the diff" : "Outside the diff"} · ${f.severity}`;
}

/** Consecutive groups, keeping the backend's order (in diff first, by severity, path, line). */
function groups(items: Finding[]): { key: string; items: Finding[] }[] {
  const out: { key: string; items: Finding[] }[] = [];
  for (const f of items) {
    const key = groupKey(f);
    const last = out[out.length - 1];
    if (last && last.key === key) last.items.push(f);
    else out.push({ key, items: [f] });
  }
  return out;
}

export function Findings({ revisionId }: { revisionId: string }) {
  const [filters, setFilters] = useState<Filters>({ inDiff: "true", severity: "", source: "" });
  const [items, setItems] = useState<Finding[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | undefined>(undefined);
  const seq = useRef(0);

  async function load(offset: number, f: Filters) {
    const mine = ++seq.current;
    setLoading(true);
    setError(undefined);
    try {
      const page = await api.findings(revisionId, {
        inDiff: f.inDiff,
        severity: f.severity || undefined,
        source: f.source || undefined,
        limit: PAGE_SIZE,
        offset,
      });
      if (mine !== seq.current) return;
      setItems((prev) => (offset === 0 ? page.items : [...prev, ...page.items]));
      setTotal(page.total);
    } catch (e) {
      if (mine !== seq.current) return;
      setError(e instanceof ApiError ? e : new ApiError(0, "Request failed"));
    } finally {
      if (mine === seq.current) setLoading(false);
    }
  }

  useEffect(() => {
    setItems([]);
    setTotal(0);
    void load(0, filters);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [revisionId, filters]);

  function update(patch: Partial<Filters>) {
    setFilters((f) => ({ ...f, ...patch }));
  }

  return (
    <section className="findings">
      <h2>Findings</h2>
      <div className="filters">
        <label>
          Show{" "}
          <select aria-label="Show" value={filters.inDiff} onChange={(e) => update({ inDiff: e.target.value as InDiff })}>
            <option value="true">In diff only</option>
            <option value="all">All</option>
          </select>
        </label>{" "}
        <label>
          Severity{" "}
          <select aria-label="Severity" value={filters.severity} onChange={(e) => update({ severity: e.target.value })}>
            <option value="">Any</option>
            {SEVERITIES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>{" "}
        <label>
          Source{" "}
          <select aria-label="Source" value={filters.source} onChange={(e) => update({ source: e.target.value })}>
            <option value="">Any</option>
            <option value="tool_confirmed">Tool-confirmed</option>
            <option value="ai_suspected">AI-suspected</option>
          </select>
        </label>{" "}
        {!loading && !error && <span className="muted">{total} total</span>}
      </div>
      <ErrorBox error={error} />
      {groups(items).map((g, i) => (
        <div key={`${i}-${g.key}`} className="finding-group">
          <h3>{g.key}</h3>
          {g.items.map((f) => (
            <FindingCard key={f.id} f={f} />
          ))}
        </div>
      ))}
      {loading ? (
        <p>Loading…</p>
      ) : !error && items.length === 0 ? (
        <p>No findings</p>
      ) : !error && items.length < total ? (
        <button type="button" onClick={() => load(items.length, filters)}>
          Load more
        </button>
      ) : null}
    </section>
  );
}
