"use client";

import { useEffect, useState } from "react";
import { Badge } from "./Badge";
import { ErrorBox } from "./ErrorBox";
import { ApiError, api } from "@/lib/api";
import type { PostedStatus as Posted } from "@/lib/types";

export const POLL_INTERVAL_MS = 3000;
export const POLL_MAX = 40;

/**
 * Job statuses are backend/app/review/jobs.py: queued, running, done, failed. A post job
 * whose worker died is "failed" with last_error "interrupted"; a retried one goes back to
 * "queued". Anything other than queued/running stops polling.
 */
const IN_FLIGHT = new Set(["queued", "running"]);

function inFlight(p: Posted): boolean {
  return p.last_job !== null && IN_FLIGHT.has(p.last_job.status);
}

/** Shows what was posted for the revision's PR. Polls while the newest post job is in flight;
 *  a new `pollKey` (after an approve) restarts polling. */
export function PostedStatus({ revisionId, pollKey = 0 }: { revisionId: string; pollKey?: number }) {
  const [data, setData] = useState<Posted | undefined>(undefined);
  const [error, setError] = useState<ApiError | undefined>(undefined);
  const [gaveUp, setGaveUp] = useState(false);
  const [restart, setRestart] = useState(0);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let calls = 0;
    setGaveUp(false);

    async function poll() {
      calls += 1;
      try {
        const res = await api.posted(revisionId);
        if (!active) return;
        setData(res);
        setError(undefined);
        if (!inFlight(res)) return;
        if (calls >= POLL_MAX) {
          setGaveUp(true);
          return;
        }
        timer = setTimeout(poll, POLL_INTERVAL_MS);
      } catch (e) {
        if (!active) return;
        setError(e instanceof ApiError ? e : new ApiError(0, "Request failed"));
      }
    }

    void poll();
    return () => {
      active = false;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [revisionId, pollKey, restart]);

  const nothing = data && data.summary === null && data.inline.length === 0 && data.last_job === null;

  return (
    <section className="posted-status">
      <h2>Posting status</h2>
      <ErrorBox error={error} />
      {!data && !error && <p className="muted">Loading posting status…</p>}
      {nothing && <p className="muted">Nothing posted yet</p>}
      {data && !nothing && (
        <>
          {data.last_job && (
            <div data-testid="posted-job">
              Latest post job: <Badge kind="status" value={data.last_job.status} />{" "}
              <span className="muted">{data.last_job.updated_at}</span>
              {data.last_job.last_error && <pre className="text-block">{data.last_job.last_error}</pre>}
            </div>
          )}
          <div data-testid="posted-summary">
            Summary comment:{" "}
            {data.summary ? (
              <>
                <Badge kind="status" value={data.summary.status} />
                {data.summary.posted_at && <span className="muted"> {data.summary.posted_at}</span>}
                {data.summary.error && <pre className="text-block">{data.summary.error}</pre>}
              </>
            ) : (
              <span className="muted">not posted</span>
            )}
          </div>
          {data.inline.length > 0 && (
            <ul className="posted-inline" aria-label="Posted inline comments">
              {data.inline.map((c, i) => (
                <li key={`${c.finding_id ?? "x"}:${c.path ?? ""}:${c.line ?? ""}:${i}`}>
                  <span className="finding-loc">
                    {c.path ?? "?"}:{c.line ?? "?"}
                  </span>{" "}
                  <Badge kind="status" value={c.status} />
                  {c.error && <pre className="text-block">{c.error}</pre>}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
      {(gaveUp || error) && (
        <p className="muted">
          {gaveUp ? "Stopped checking; the post job is still in progress. " : ""}
          <button type="button" onClick={() => setRestart((r) => r + 1)}>
            Refresh status
          </button>
        </p>
      )}
    </section>
  );
}
