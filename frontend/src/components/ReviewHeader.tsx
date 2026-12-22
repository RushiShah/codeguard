import { Badge } from "./Badge";
import type { Analysis, PullDetail, Review } from "@/lib/types";

/** Fixed text per non-success AI status; the raw ai_error is shown separately as text. */
export const AI_STATUS_TEXT: Record<string, string> = {
  skipped_privacy: "AI review skipped: the project's privacy mode keeps code from leaving. Tool findings are still shown.",
  disabled: "AI review is disabled; tool findings are still shown.",
  budget_exceeded: "AI review skipped: the AI budget was exceeded. Tool findings are still shown.",
  unavailable: "AI review unavailable; tool findings are still shown.",
  failed: "AI review failed; tool findings are still shown.",
};
const AI_STATUS_FALLBACK = "AI review did not complete; tool findings are still shown.";
// The backend stores "done" for a successful AI run; "ok" is accepted too.
const AI_OK = new Set(["done", "ok"]);

export function isGithubUrl(url: unknown): url is string {
  return typeof url === "string" && url.startsWith("https://github.com/");
}

/** Reasons are backend lists of strings; anything else is stringified and shown as text. */
function reasonText(r: unknown): string {
  if (typeof r === "string") return r;
  try {
    return JSON.stringify(r) ?? String(r);
  } catch {
    return String(r);
  }
}

function Reasons({ items, label }: { items: unknown[] | undefined; label: string }) {
  if (!Array.isArray(items) || items.length === 0) return null;
  return (
    <ul aria-label={label} className="reasons">
      {items.map((r, i) => (
        <li key={i}>{reasonText(r)}</li>
      ))}
    </ul>
  );
}

export function ReviewHeader({
  pull,
  review,
  analysis,
}: {
  pull: PullDetail;
  review?: Review;
  analysis?: Analysis;
}) {
  const risk = review?.risk_level ?? analysis?.risk_level ?? null;
  return (
    <header className="review-header">
      <h1 className="review-title">{`#${pull.number} ${pull.title}`}</h1>
      <p className="muted">
        by {pull.author} · {pull.head_ref} → {pull.base_ref}
        {isGithubUrl(pull.html_url) && (
          <>
            {" · "}
            <a href={pull.html_url} target="_blank" rel="noopener noreferrer">
              Open on GitHub
            </a>
          </>
        )}
      </p>
      {review && (
        <div className="review-verdict">
          <div>
            <strong>Recommendation: </strong>
            <Badge kind="recommendation" value={review.recommendation} />
            <Reasons items={review.recommendation_reasons} label="Recommendation reasons" />
          </div>
        </div>
      )}
      {risk && (
        <div className="review-risk">
          <strong>Risk: </strong>
          <Badge kind="risk" value={risk} />
          <Reasons items={analysis?.risk_reasons} label="Risk reasons" />
        </div>
      )}
      {review?.inputs_incomplete && <div className="banner banner-warn">Some inputs were incomplete</div>}
      {review && !AI_OK.has(review.ai_status) && (
        <div className="banner banner-warn" data-testid="ai-status-banner">
          <div>{Object.hasOwn(AI_STATUS_TEXT, review.ai_status) ? AI_STATUS_TEXT[review.ai_status] : AI_STATUS_FALLBACK}</div>
          {review.ai_error && <div className="muted">Detail: {review.ai_error}</div>}
        </div>
      )}
      {review?.ai_summary && (
        <section className="ai-box" aria-label="AI summary (AI-generated, may be wrong)">
          <h2>AI summary (AI-generated, may be wrong)</h2>
          <pre>{review.ai_summary}</pre>
        </section>
      )}
      {review?.ai_change_request && (
        <section className="ai-box" aria-label="AI change request (AI-generated, may be wrong)">
          <h2>AI change request (AI-generated, may be wrong)</h2>
          <pre>{review.ai_change_request}</pre>
        </section>
      )}
    </header>
  );
}
