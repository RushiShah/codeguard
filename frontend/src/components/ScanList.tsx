"use client";

import Link from "next/link";
import { Badge } from "./Badge";
import { SEVERITIES } from "./Findings";
import { isUuid } from "@/lib/uuid";
import type { ScanListItem } from "@/lib/types";

export function formatDate(value: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : `${d.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

export function ScanList({ items }: { items: ScanListItem[] }) {
  return (
    <table className="inbox-table">
      <thead>
        <tr>
          <th>Project</th>
          <th>Snapshot</th>
          <th>Status</th>
          <th>Findings</th>
          <th>Date</th>
        </tr>
      </thead>
      <tbody>
        {items.map((s) => (
          <tr key={s.id}>
            <td>
              {isUuid(s.id) ? (
                <Link href={`/scans/${s.id}`}>{s.project_name}</Link>
              ) : (
                s.project_name
              )}
            </td>
            <td>{s.snapshot_ref}</td>
            <td>
              <Badge kind="status" value={s.status} />
            </td>
            <td>
              {SEVERITIES.filter((sev) => (s.severity_counts[sev] ?? 0) > 0).map((sev) => (
                <span key={sev} className="sev-count">
                  <Badge kind="severity" value={sev} /> <span>{s.severity_counts[sev]}</span>{" "}
                </span>
              ))}
              {s.findings_total === 0 && <span className="muted">None</span>}
            </td>
            <td>{formatDate(s.created_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
