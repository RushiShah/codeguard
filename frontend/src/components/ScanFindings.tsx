"use client";

import { useEffect, useRef, useState } from "react";
import { Badge } from "./Badge";
import { ErrorBox } from "./ErrorBox";
import { SEVERITIES, SourceBadge, TriageBadge } from "./Findings";
import { ApiError, api } from "@/lib/api";
import type { ScanFinding } from "@/lib/types";

export const SCAN_PAGE_SIZE = 50;

function lines(f: ScanFinding): string {
  return f.end_line > f.start_line ? `${f.start_line}-${f.end_line}` : `${f.start_line}`;
}

/**
 * Every field (title, path, snippet, why, fix, triage note, rule id) is untrusted repo/tool/AI
 * content: rendered only as React text nodes or inside <pre>. The fix is never applied.
 */
export function ScanFindingCard({ f }: { f: ScanFinding }) {
  const falsePositive = f.triage === "likely_false_positive";
  return (
    <article data-testid="finding" className={`finding${falsePositive ? " muted" : ""}`}>
      <div className="finding-meta">
        <Badge kind="severity" value={f.severity} /> <SourceBadge source={f.source} />{" "}
        <code className="finding-loc">{`${f.path}:${lines(f)}`}</code>{" "}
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
          <strong>Suggested fix (not applied)</strong>
          <pre className="snippet">{f.suggested_fix}</pre>
        </div>
      )}
      {f.triage_note && (
        <p className="triage-note">
          <strong>Triage note (AI-generated, untrusted): </strong>
          {f.triage_note}
        </p>
      )}
    </article>
  );
}

interface Query {
  severity: string;
  source: string;
  tool: string;
  q: string;
  fp: boolean;
  offset: number;
}

const INITIAL: Query = { severity: "", source: "", tool: "", q: "", fp: false, offset: 0 };

/** Mount only for a ready scan: it requests findings immediately. */
export function ScanFindings({ scanId, tools }: { scanId: string; tools: string[] }) {
  const [query, setQuery] = useState<Query>(INITIAL);
  const [pathDraft, setPathDraft] = useState("");
  const [items, setItems] = useState<ScanFinding[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | undefined>(undefined);
  const seq = useRef(0);

  useEffect(() => {
    const mine = ++seq.current;
    setLoading(true);
    setError(undefined);
    api
      .scanFindings(scanId, {
        severity: query.severity || undefined,
        source: query.source || undefined,
        tool: query.tool || undefined,
        q: query.q || undefined,
        includeFalsePositives: query.fp || undefined,
        limit: SCAN_PAGE_SIZE,
        offset: query.offset,
      })
      .then((page) => {
        if (mine !== seq.current) return;
        setItems(page.items);
        setTotal(page.total);
        setLoading(false);
      })
      .catch((e: unknown) => {
        if (mine !== seq.current) return;
        setItems([]);
        setTotal(0);
        setError(e instanceof ApiError ? e : new ApiError(0, e instanceof Error && e.message ? e.message : "Request failed"));
        setLoading(false);
      });
    return () => {
      // A newer request (or unmount) invalidates this one.
      seq.current += 1;
    };
  }, [scanId, query]);

  const change = (patch: Partial<Query>) => setQuery((q) => ({ ...q, ...patch, offset: 0 }));
  const from = items.length === 0 ? 0 : query.offset + 1;
  const to = query.offset + items.length;

  return (
    <div className="scan-findings">
      <form
        className="filters"
        onSubmit={(e) => {
          e.preventDefault();
          change({ q: pathDraft.trim() });
        }}
      >
        <label>
          Severity{" "}
          <select aria-label="Severity" value={query.severity} onChange={(e) => change({ severity: e.target.value })}>
            <option value="">Any</option>
            {SEVERITIES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
        <label>
          Source{" "}
          <select aria-label="Source" value={query.source} onChange={(e) => change({ source: e.target.value })}>
            <option value="">Any</option>
            <option value="tool_confirmed">Tool-confirmed</option>
            <option value="ai_suspected">AI-suspected</option>
          </select>
        </label>
        <label>
          Tool{" "}
          <select aria-label="Tool" value={query.tool} onChange={(e) => change({ tool: e.target.value })}>
            <option value="">Any</option>
            {tools.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </label>
        <label>
          Path contains{" "}
          <input type="text" aria-label="Path contains" value={pathDraft} onChange={(e) => setPathDraft(e.target.value)} />
        </label>
        <button type="submit">Search</button>
        <label>
          <input
            type="checkbox"
            aria-label="Show likely false positives"
            checked={query.fp}
            onChange={(e) => change({ fp: e.target.checked })}
          />{" "}
          Show likely false positives
        </label>
        {!loading && !error && <span className="muted">{total} total</span>}
      </form>
      <ErrorBox error={error} />
      {items.map((f) => (
        <ScanFindingCard key={f.id} f={f} />
      ))}
      {loading ? (
        <p>Loading…</p>
      ) : !error && items.length === 0 ? (
        <p>No findings match</p>
      ) : null}
      <div className="pager">
        <button
          type="button"
          disabled={loading || query.offset === 0}
          onClick={() => setQuery((q) => ({ ...q, offset: Math.max(0, q.offset - SCAN_PAGE_SIZE) }))}
        >
          Previous
        </button>{" "}
        <button
          type="button"
          disabled={loading || query.offset + items.length >= total}
          onClick={() => setQuery((q) => ({ ...q, offset: q.offset + SCAN_PAGE_SIZE }))}
        >
          Next
        </button>{" "}
        {!loading && items.length > 0 && (
          <span className="muted">
            {from}–{to} of {total}
          </span>
        )}
      </div>
    </div>
  );
}
