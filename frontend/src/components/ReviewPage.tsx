"use client";

import { useState, type ReactNode } from "react";
import { Badge } from "./Badge";
import { DraftPanel } from "./DraftPanel";
import { ErrorBox } from "./ErrorBox";
import { FilesList } from "./FilesList";
import { Findings } from "./Findings";
import { PostedStatus } from "./PostedStatus";
import { PreviewPanel } from "./PreviewPanel";
import { ReviewHeader } from "./ReviewHeader";
import { api } from "@/lib/api";
import type { PullDetail, Revision, ToolRun } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const IN_PROGRESS = new Set(["pending", "ingesting", "running"]);

function defaultRevision(pull: PullDetail): Revision | undefined {
  return pull.revisions.find((r) => r.head_sha === pull.latest_head_sha) ?? pull.revisions[0];
}

function revisionLabel(r: Revision, latest: string): string {
  const when = r.created_at ? ` · ${r.created_at}` : "";
  return `${r.head_sha.slice(0, 7)} · ${r.status}${when}${r.head_sha === latest ? " (latest)" : ""}`;
}

function ToolRuns({ runs }: { runs: ToolRun[] }) {
  if (runs.length === 0) return <p className="muted">No tool runs yet</p>;
  return (
    <ul className="tool-runs">
      {runs.map((t) => (
        <li key={t.tool}>
          <span>{t.tool}</span> <Badge kind="status" value={t.status} />{" "}
          <span className="muted">
            {t.findings_total} findings · {t.duration_ms} ms
          </span>
          {t.error && <div className="muted">{t.error}</div>}
        </li>
      ))}
    </ul>
  );
}

/** Draft editor, exact preview with Approve, and posting status for one revision. */
function Posting({ revisionId }: { revisionId: string }) {
  const [dirty, setDirty] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [pollKey, setPollKey] = useState(0);
  return (
    <>
      <DraftPanel
        revisionId={revisionId}
        onDirtyChange={setDirty}
        onSaved={() => setRefreshKey((k) => k + 1)}
      />
      <PreviewPanel
        revisionId={revisionId}
        refreshKey={refreshKey}
        dirty={dirty}
        onApproved={() => setPollKey((k) => k + 1)}
      />
      <PostedStatus revisionId={revisionId} pollKey={pollKey} />
    </>
  );
}

/** Loads and shows everything for one revision. Keyed by revision id by the caller. */
function RevisionView({
  pull,
  revision,
  toolbar,
  onReload,
}: {
  pull: PullDetail;
  revision: Revision;
  toolbar: ReactNode;
  onReload: () => void;
}) {
  const rid = revision.id;
  const review = useApi(() => api.review(rid), [rid]);
  const analysis = useApi(() => api.analysis(rid), [rid]);
  const files = useApi(() => api.files(rid), [rid]);
  const toolRuns = useApi(() => api.toolRuns(rid), [rid]);

  const noReview = review.error?.status === 404 && review.error.detail === "no review yet";
  const reviewError = noReview ? undefined : review.error;
  const analysisError = analysis.error?.status === 404 ? undefined : analysis.error;
  const inProgress = IN_PROGRESS.has(revision.status);

  return (
    <div>
      <ReviewHeader pull={pull} review={review.error ? undefined : review.data} analysis={analysis.error ? undefined : analysis.data} />
      <div className="revision-bar">
        {toolbar}{" "}
        <span data-testid="revision-status">
          Status: <Badge kind="status" value={revision.status} />
        </span>
        {(inProgress || noReview) && (
          <>
            {" "}
            <button type="button" onClick={onReload}>
              Reload
            </button>
          </>
        )}
      </div>
      {inProgress && <p className="muted">This revision is still being processed.</p>}
      {revision.error && (
        <div className="banner banner-warn">
          <strong>Revision error: </strong>
          {revision.error}
        </div>
      )}
      {revision.patches_truncated && <p className="muted">Some patches were too large and were truncated.</p>}
      <ErrorBox error={reviewError} />
      <ErrorBox error={analysisError} />
      {review.loading && !review.data && !review.error ? <p>Loading review…</p> : null}
      {noReview && (
        <p className="banner">
          Review not generated yet <span className="muted">(revision status: {revision.status})</span>
        </p>
      )}

      <section data-testid="posting-slot" className="posting-slot">
        {review.data && !review.error ? (
          <Posting revisionId={rid} />
        ) : (
          <p className="muted">Draft and posting controls appear once the review is generated.</p>
        )}
      </section>

      <Findings revisionId={rid} />

      <section>
        <h2>Tool runs</h2>
        <ErrorBox error={toolRuns.error} />
        {toolRuns.data && <ToolRuns runs={toolRuns.data} />}
      </section>

      <section>
        <h2>Changed files</h2>
        <ErrorBox error={files.error} />
        {files.data && <FilesList files={files.data} />}
      </section>
    </div>
  );
}

export function ReviewPage({ pullId }: { pullId: string }) {
  const pull = useApi(() => api.pull(pullId), [pullId]);
  const [selected, setSelected] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  if (pull.error) return <ErrorBox error={pull.error} />;
  if (!pull.data) return <p>Loading…</p>;

  const pr = pull.data;
  const revisions = Array.isArray(pr.revisions) ? pr.revisions : [];
  const current = revisions.find((r) => r.id === selected) ?? defaultRevision({ ...pr, revisions });

  if (!current) {
    return (
      <div>
        <ReviewHeader pull={pr} />
        <p>No revision yet</p>
        <button type="button" onClick={pull.reload}>
          Reload
        </button>
      </div>
    );
  }

  const toolbar = (
    <label>
      Revision{" "}
      <select aria-label="Revision" value={current.id} onChange={(e) => setSelected(e.target.value)}>
        {revisions.map((r) => (
          <option key={r.id} value={r.id}>
            {revisionLabel(r, pr.latest_head_sha)}
          </option>
        ))}
      </select>
    </label>
  );

  return (
    <RevisionView
      key={`${current.id}:${reloadKey}`}
      pull={pr}
      revision={current}
      toolbar={toolbar}
      onReload={() => {
        pull.reload();
        setReloadKey((k) => k + 1);
      }}
    />
  );
}
