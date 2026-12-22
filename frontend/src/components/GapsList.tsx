import type { ScanGap } from "@/lib/types";

const KIND_LABEL: Record<string, string> = {
  file_too_large: "Files too large to scan",
  binary_skipped: "Binary files skipped",
  tool_not_run: "Tool did not run",
  tool_partial: "Tool only partly ran",
  findings_capped: "Findings capped",
  nothing_scannable: "Nothing scannable",
  index_limit: "Index limit reached",
  ai_not_run: "AI review did not run",
  ai_partial: "AI review only partly ran",
};

export const MAX_GAP_EXAMPLES = 5;

/** Detail and example paths come from repo/tool/AI content: rendered as text only. */
export function GapsList({ gaps, ready }: { gaps: ScanGap[]; ready: boolean }) {
  if (gaps.length === 0) return ready ? <p className="muted">No gaps recorded</p> : null;
  return (
    <ul className="gap-list">
      {gaps.map((g, i) => (
        <li key={`${i}-${g.kind}`} data-testid="gap">
          <strong>{Object.hasOwn(KIND_LABEL, g.kind) ? KIND_LABEL[g.kind] : g.kind}</strong>{" "}
          <span className="badge badge-neutral">{g.count}</span>
          {g.detail && <div>{g.detail}</div>}
          {g.examples.length > 0 && (
            <ul className="gap-examples">
              {g.examples.slice(0, MAX_GAP_EXAMPLES).map((p, j) => (
                <li key={j}>
                  <code>{p}</code>
                </li>
              ))}
            </ul>
          )}
        </li>
      ))}
    </ul>
  );
}
