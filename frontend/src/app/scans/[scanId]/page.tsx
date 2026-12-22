"use client";

import { useParams } from "next/navigation";
import { ScanReport } from "@/components/ScanReport";

import { isUuid } from "@/lib/uuid";

export default function ScanPage() {
  const params = useParams<{ scanId: string }>();
  const raw = params?.scanId;
  if (!isUuid(raw)) {
    return (
      <div>
        <h1>Scan</h1>
        <p>Scan not found.</p>
      </div>
    );
  }
  return <ScanReport scanId={raw.toLowerCase()} />;
}
