"use client";

import { Badge } from "./Badge";
import { ErrorBox } from "./ErrorBox";
import { ScanFindingCard, ScanFindings } from "./ScanFindings";
import { GapsList } from "./GapsList";
import { formatDate } from "./ScanList";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import { isFinalScan, usePolling } from "@/lib/usePolling";
import type { ScanDetail } from "@/lib/types";

export const TOP_LIMIT = 20;

const AI_EXPLANATION: Record<string, string> = {
  skipped_privacy: "Tools only: no code was sent to an AI provider",
  disabled: "AI review is not configured",
  budget_exceeded: "The monthly AI token cap was reached",
  unavailable: "The AI provider was not available",
  failed: "The AI review failed",
};

function stackText(stack: Record<string, unknown>): string {
  return Object.entries(stack)
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join("; ");
}

function AiLine({ scan, final }: { scan: ScanDetail; final: boolean }) {
  const s = scan.ai_status;
  if (s === "pending") return final ? null : <p>AI review: pending</p>;
  if (s === "done") return <p>AI review: done{scan.ai_model ? ` · model ${scan.ai_model}` : ""}</p>;
  const text =
    s === "unavailable" && scan.ai_error === "secret_scan_incomplete"
      ? "The AI review was skipped because the secret scan did not complete"
      : Object.hasOwn(AI_EXPLANATION, s)
        ? AI_EXPLANATION[s]
        : `AI review: ${s}`;
  return (
    <p>
      {text}
      {s === "failed" && scan.ai_error ? `: ${scan.ai_error}` : ""}
    </p>
  );
}

function CountList({ title, counts }: { title: string; counts: Record<string, number> }) {
  const entries = Object.entries(counts);
  return (
    <div>
      <h3>{title}</h3>
      {entries.length === 0 ? (
        <p className="muted">None</p>
      ) : (
        <ul className="count-list">
          {entries.map(([k, v]) => (
            <li key={k}>
              <span>{k}</span>: <strong>{v}</strong>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function TopFindings({ scanId }: { scanId: string }) {
  const top = useApi(() => api.scanTop(scanId, TOP_LIMIT), [scanId]);
  return (
    <section>
      <h2>Top findings</h2>
      <ErrorBox error={top.error} />
      {top.loading && !top.data ? (
        <p>Loading…</p>
      ) : top.data && top.data.length === 0 ? (
        <p className="muted">No findings to show</p>
      ) : (
        top.data?.map((f) => <ScanFindingCard key={f.id} f={f} />)
      )}
    </section>
  );
}

export function ScanReport({ scanId }: { scanId: string }) {
  const scan = useApi(() => api.scan(scanId), [scanId]);
  const data = scan.data;
  const active = data !== undefined && !isFinalScan(data.status);
  const exhausted = usePolling(active, scan.reload);

  if (!data) {
    return (
      <div>
        <h1>Scan</h1>
        <ErrorBox error={scan.error} />
        {scan.loading && <p>Loading…</p>}
      </div>
    );
  }

  const final = isFinalScan(data.status);
  const ready = data.status === "ready";
  return (
    <div className="scan-report">
      <div className="page-head">
        <h1>{data.project_name}</h1>
        {ready && (
          <a download={`scan-${scanId}.md`} href={api.scanExportUrl(scanId)}>
            Export Markdown
          </a>
        )}
      </div>
      <ErrorBox error={scan.error} />
      <p>
        <span>{data.snapshot_ref}</span> <span className="badge badge-neutral">{data.privacy_mode}</span>{" "}
        <Badge kind="status" value={data.status} /> <span className="muted">{formatDate(data.created_at)}</span>
      </p>
      {Object.keys(data.stack).length > 0 && <p className="muted">Stack — {stackText(data.stack)}</p>}
      <AiLine scan={data} final={final} />
      {active && <p role="status">Scan in progress… this page refreshes every 5 seconds.</p>}
      {exhausted && active && (
        <p className="banner banner-warn">This scan is taking longer than expected. Reload the page to check again.</p>
      )}
      {data.status === "failed" && (
        <div role="alert" className="error-box">
          {data.error || "The scan failed"}
        </div>
      )}
      {data.status === "failed" && data.gaps.length > 0 && (
        <section>
          <h2>Scan gaps</h2>
          <GapsList gaps={data.gaps} ready={false} />
        </section>
      )}
      {ready && (
        <>
          <section className="ai-box">
            <h2>AI summary</h2>
            <p className="marker">AI-generated, untrusted</p>
            {data.ai_summary ? <p className="summary-text">{data.ai_summary}</p> : <p className="muted">No AI summary</p>}
          </section>
          <section>
            <h2>Counts</h2>
            <CountList title="By severity" counts={data.counts.by_severity} />
            <CountList title="By source" counts={data.counts.by_source} />
            <CountList title="By tool" counts={data.counts.by_tool} />
            {data.likely_false_positive > 0 && (
              <p className="muted">{data.likely_false_positive} likely false positives hidden by default</p>
            )}
          </section>
          <section>
            <h2>Scan gaps</h2>
            <GapsList gaps={data.gaps} ready />
          </section>
          <section>
            <h2>Tool runs</h2>
            {data.tool_runs.length === 0 ? (
              <p className="muted">No tool runs recorded</p>
            ) : (
              <table className="files-table">
                <thead>
                  <tr>
                    <th>Tool</th>
                    <th>Status</th>
                    <th>Duration</th>
                    <th>Stored / found</th>
                    <th>Error</th>
                  </tr>
                </thead>
                <tbody>
                  {data.tool_runs.map((t, i) => (
                    <tr key={`${i}-${t.tool}`}>
                      <td>{t.tool}</td>
                      <td>
                        <Badge kind="status" value={t.status} />
                      </td>
                      <td>{`${(t.duration_ms / 1000).toFixed(1)} s`}</td>
                      <td>{`${t.findings_stored} / ${t.findings_total}`}</td>
                      <td>{t.error}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
          <TopFindings scanId={scanId} />
          <section>
            <h2>All findings</h2>
            <ScanFindings scanId={scanId} tools={Object.keys(data.counts.by_tool)} />
          </section>
        </>
      )}
    </div>
  );
}
