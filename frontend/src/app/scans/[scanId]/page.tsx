"use client";

import { useParams } from "next/navigation";
import { ScanReport } from "@/components/ScanReport";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export default function ScanPage() {
  const params = useParams<{ scanId: string }>();
  const raw = params?.scanId;
  if (typeof raw !== "string" || !UUID_RE.test(raw)) {
    return (
      <div>
        <h1>Scan</h1>
        <p>Scan not found.</p>
      </div>
    );
  }
  return <ScanReport scanId={raw.toLowerCase()} />;
}
