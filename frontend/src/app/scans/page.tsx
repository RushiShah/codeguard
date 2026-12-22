"use client";

import { ErrorBox } from "@/components/ErrorBox";
import { ScanList } from "@/components/ScanList";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import { isFinalScan, usePolling } from "@/lib/usePolling";

export default function ScansPage() {
  const scans = useApi(api.scans, []);
  const active = (scans.data ?? []).some((s) => !isFinalScan(s.status));
  const exhausted = usePolling(active, scans.reload);
  const items = scans.data ?? [];

  return (
    <div>
      <div className="page-head">
        <h1>Scans</h1>
        <button type="button" onClick={scans.reload}>
          Refresh
        </button>
      </div>
      <ErrorBox error={scans.error} />
      {exhausted && active && <p className="muted">Some scans are taking longer than expected. Refresh to check again.</p>}
      {scans.loading && !scans.data ? (
        <p>Loading…</p>
      ) : scans.data && items.length === 0 ? (
        <p>No scans yet. Start one from the Projects page.</p>
      ) : items.length > 0 ? (
        <ScanList items={items} />
      ) : null}
    </div>
  );
}
