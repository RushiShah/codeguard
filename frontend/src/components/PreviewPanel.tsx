"use client";

import { useRef, useState } from "react";
import { Badge } from "./Badge";
import { ErrorBox } from "./ErrorBox";
import { ApiError, api } from "@/lib/api";
import type { Preview } from "@/lib/types";
import { useApi } from "@/lib/useApi";

export const WRITE_DISABLED_NOTICE = "Posting is disabled on the server (GITHUB_WRITE_ENABLED)";
export const CONFIRM_TEXT = "Post this exact preview to GitHub as a comment?";

interface PreviewPanelProps {
  revisionId: string;
  refreshKey: number;
  /** The draft has edits that are not saved yet (the preview does not include them). */
  dirty?: boolean;
  /** Called after the backend accepted the approval (202). */
  onApproved?: () => void;
}

/** What approve will send: captured from the preview on screen when Approve is clicked. */
interface Pending {
  hash: string;
  ids: string[];
  headSha: string;
  /** The exact preview object the confirm step was opened for. */
  forData: Preview;
}

function chosenIds(p: Preview): string[] {
  return p.inline.filter((c) => c.eligible && c.selected).map((c) => c.finding_id);
}

/** A new refreshKey (draft saved) remounts the panel: fresh fetch, selection back to the backend's. */
export function PreviewPanel(props: PreviewPanelProps) {
  return <PreviewView key={`${props.revisionId}:${props.refreshKey}`} {...props} />;
}

function PreviewView({ revisionId, dirty = false, onApproved }: PreviewPanelProps) {
  const [ids, setIds] = useState<string[]>([]);
  const idsKey = ids.join(",");
  const preview = useApi(() => api.preview(revisionId, ids), [revisionId, idsKey]);
  const [pending, setPending] = useState<Pending | null>(null);
  const [approving, setApproving] = useState(false);
  const [approveError, setApproveError] = useState<ApiError | undefined>(undefined);
  const [queued, setQueued] = useState(false);
  const approvingRef = useRef(false);

  const data = preview.error ? undefined : preview.data;
  const busy = preview.loading || approving;

  // Any change to what is on screen cancels a confirm step that was opened for older content
  // (state adjusted during render, so it never shows for even one frame).
  const pendingStale =
    pending !== null &&
    (dirty || busy || data === undefined || pending.forData !== data || pending.hash !== data.preview_hash);
  if (pendingStale) setPending(null);
  const pendingValid = pending !== null && !pendingStale;

  function toggle(findingId: string) {
    if (!data || busy || pending) return;
    if (!data.inline.some((c) => c.finding_id === findingId && c.eligible)) return;
    const current = chosenIds(data);
    const next = current.includes(findingId)
      ? current.filter((i) => i !== findingId)
      : [...current, findingId];
    setQueued(false);
    setIds(next);
  }

  function startApprove() {
    if (!data || !data.write_enabled || dirty || busy) return;
    setApproveError(undefined);
    setQueued(false);
    setPending({ hash: data.preview_hash, ids: chosenIds(data), headSha: data.head_sha, forData: data });
  }

  async function confirm() {
    if (!pendingValid || !pending || approvingRef.current) return;
    approvingRef.current = true;
    setApproving(true);
    const body = { preview_hash: pending.hash, inline_finding_ids: pending.ids };
    setPending(null);
    try {
      await api.approve(revisionId, body);
      setQueued(true);
      onApproved?.();
    } catch (e) {
      const err = e instanceof ApiError ? e : new ApiError(0, "Request failed");
      setApproveError(err);
      if (err.status === 409 || err.status === 422) preview.reload();
    } finally {
      approvingRef.current = false;
      setApproving(false);
    }
  }

  return (
    <section className="preview-panel">
      <h2>Preview (exactly what will be posted)</h2>
      <ErrorBox error={preview.error} />
      {preview.loading && <p className="muted">Loading preview…</p>}
      {data && (
        <>
          <p>
            Head <code>{data.head_sha}</code>
          </p>
          {data.warnings.length > 0 && (
            <ul className="warnings" aria-label="Preview warnings">
              {data.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          )}
          <pre className="preview-body" data-testid="preview-summary">
            {data.summary_body}
          </pre>

          <h3>Inline comments</h3>
          {data.inline.length === 0 ? (
            <p className="muted">No inline comment candidates</p>
          ) : (
            <ul className="inline-list">
              {data.inline.map((c) => (
                <li key={c.finding_id} className={c.eligible ? "inline-item" : "inline-item muted"}>
                  <label>
                    <input
                      type="checkbox"
                      checked={c.eligible && c.selected}
                      disabled={!c.eligible || busy || pending !== null}
                      onChange={() => toggle(c.finding_id)}
                    />{" "}
                    <Badge kind="severity" value={c.severity} />{" "}
                    <span className="finding-loc">
                      {c.path}:{c.line}
                    </span>{" "}
                    <span>{c.title}</span>
                  </label>
                  {c.reason && (
                    <>
                      {" "}
                      <span className="reason">{c.reason}</span>
                    </>
                  )}
                  <pre className="text-block">{c.body}</pre>
                </li>
              ))}
            </ul>
          )}

          {!data.write_enabled ? (
            <p className="banner banner-warn">{WRITE_DISABLED_NOTICE}</p>
          ) : (
            <div className="approve-bar">
              <button
                type="button"
                onClick={startApprove}
                disabled={dirty || busy || pending !== null}
              >
                {approving ? "Approving…" : "Approve and post"}
              </button>
              {dirty && (
                <p className="muted">
                  Save the draft before approving: the preview does not include unsaved edits.
                </p>
              )}
            </div>
          )}

          {pendingValid && pending && (
            <div role="group" aria-label="Confirm posting" className="banner banner-warn confirm-box">
              <p>
                <strong>{CONFIRM_TEXT}</strong>
              </p>
              <p>
                Head <code>{pending.headSha.slice(0, 7)}</code> · {pending.ids.length} inline comment
                {pending.ids.length === 1 ? "" : "s"}
              </p>
              <button type="button" onClick={confirm}>
                Yes, post it
              </button>{" "}
              <button type="button" onClick={() => setPending(null)}>
                Cancel
              </button>
            </div>
          )}
        </>
      )}
      <ErrorBox error={approveError} />
      {queued && <p className="banner">Approved. Posting queued; see the posting status below.</p>}
    </section>
  );
}
