export type BadgeKind = "recommendation" | "severity" | "risk" | "status";

interface Entry {
  label: string;
  cls: string;
}

const RECOMMENDATION: Record<string, Entry> = {
  request_changes: { label: "Request changes", cls: "badge-critical" },
  review_carefully: { label: "Review carefully", cls: "badge-medium" },
  no_blocking_issues_found: { label: "No blocking issues found", cls: "badge-low" },
};
const LEVELS: Record<string, Entry> = {
  critical: { label: "critical", cls: "badge-critical" },
  high: { label: "high", cls: "badge-high" },
  medium: { label: "medium", cls: "badge-medium" },
  low: { label: "low", cls: "badge-low" },
  info: { label: "info", cls: "badge-info" },
};
const STATUS: Record<string, Entry> = {
  ready: { label: "ready", cls: "badge-low" },
  done: { label: "done", cls: "badge-low" },
  completed: { label: "completed", cls: "badge-low" },
  posted: { label: "posted", cls: "badge-low" },
  pending: { label: "pending", cls: "badge-info" },
  queued: { label: "queued", cls: "badge-info" },
  ingesting: { label: "ingesting", cls: "badge-info" },
  running: { label: "running", cls: "badge-info" },
  failed: { label: "failed", cls: "badge-high" },
  error: { label: "error", cls: "badge-high" },
};

const MAPS: Record<BadgeKind, Record<string, Entry>> = {
  recommendation: RECOMMENDATION,
  severity: LEVELS,
  risk: LEVELS,
  status: STATUS,
};

/** Renders backend/AI values as plain text only; unknown values get a neutral class. */
export function Badge({ kind, value }: { kind: BadgeKind; value: string }) {
  const entry = Object.hasOwn(MAPS[kind], value) ? MAPS[kind][value] : undefined;
  return <span className={`badge ${entry ? entry.cls : "badge-neutral"}`}>{entry ? entry.label : value}</span>;
}
