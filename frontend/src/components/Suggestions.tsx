"use client";

import { useEffect, useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";

export const SUGGEST_POLL_INTERVAL_MS = 5000;
export const SUGGEST_POLL_MAX = 24;

const AI_LABEL = "AI-drafted — guidance only, disabled until you accept";

function asError(e: unknown): Error {
  return e instanceof Error ? e : new Error("Request failed");
}

/** Project scope only: recommended starter packs, and AI-drafted guidance rules waiting for
 *  the owner's decision. Drafted text (key, title, guidance) is untrusted model output and is
 *  rendered as text only. `onChanged` refreshes the page's rule list (adopt and accept add rules). */
export function Suggestions({ projectId, onChanged }: { projectId: string; onChanged: () => void }) {
  const recs = useApi(() => api.recommendations(projectId), [projectId]);
  const drafts = useApi(() => api.rules({ projectId, status: "suggested" }), [projectId]);
  const reloadDrafts = drafts.reload;

  const [adopting, setAdopting] = useState<Record<string, boolean>>({});
  const [adopted, setAdopted] = useState<{ title: string; created: number; skipped: number } | undefined>(undefined);
  const [adoptError, setAdoptError] = useState<Error | undefined>(undefined);

  const [suggesting, setSuggesting] = useState(false);
  const [pollKey, setPollKey] = useState(0);
  const [polling, setPolling] = useState(false);
  const [suggestError, setSuggestError] = useState<Error | undefined>(undefined);

  const [deciding, setDeciding] = useState<Record<string, boolean>>({});
  const [decideError, setDecideError] = useState<Error | undefined>(undefined);

  // After a suggest job is queued, refresh the drafts every 5 s, at most 24 times.
  useEffect(() => {
    if (pollKey === 0) return;
    let count = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setPolling(true);
    const step = () => {
      count += 1;
      reloadDrafts();
      if (count >= SUGGEST_POLL_MAX) {
        timer = undefined;
        setPolling(false);
        return;
      }
      timer = setTimeout(step, SUGGEST_POLL_INTERVAL_MS);
    };
    timer = setTimeout(step, SUGGEST_POLL_INTERVAL_MS);
    return () => {
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [pollKey, reloadDrafts]);

  async function adopt(packId: string, title: string) {
    if (adopting[packId]) return;
    setAdopting((b) => ({ ...b, [packId]: true }));
    setAdoptError(undefined);
    try {
      const res = await api.adoptPack(packId);
      setAdopted({ title, ...res });
      recs.reload();
      onChanged();
    } catch (e) {
      setAdoptError(asError(e));
    } finally {
      setAdopting((b) => ({ ...b, [packId]: false }));
    }
  }

  async function suggest() {
    if (suggesting || polling) return;
    setSuggesting(true);
    setSuggestError(undefined);
    try {
      await api.suggest(projectId);
      setPollKey((k) => k + 1);
    } catch (e) {
      setSuggestError(asError(e));
    } finally {
      setSuggesting(false);
    }
  }

  async function decide(ruleId: string, accept: boolean) {
    if (deciding[ruleId]) return;
    setDeciding((b) => ({ ...b, [ruleId]: true }));
    setDecideError(undefined);
    try {
      await (accept ? api.acceptRule(ruleId) : api.rejectRule(ruleId));
      reloadDrafts();
      if (accept) onChanged();
    } catch (e) {
      setDecideError(asError(e));
    } finally {
      setDeciding((b) => ({ ...b, [ruleId]: false }));
    }
  }

  const recList = recs.data ?? [];
  const draftList = drafts.data ?? [];

  return (
    <div className="suggestions">
      <h3>Recommended packs</h3>
      <p className="muted">
        Starter packs that match this project&apos;s latest default-branch import and are not adopted yet.
        Adopting copies the pack&apos;s rules into the organisation defaults.
      </p>
      <ErrorBox error={recs.error} />
      <ErrorBox error={adoptError} />
      {adopted && (
        <p className="marker" role="status">
          Adopted {adopted.title}: created {adopted.created}, skipped {adopted.skipped}
        </p>
      )}
      {recs.loading && !recs.data ? (
        <p>Loading…</p>
      ) : recs.data && recList.length === 0 ? (
        <p className="muted">No starter packs to recommend.</p>
      ) : (
        <ul className="pack-list">
          {recList.map((r) => (
            <li key={r.pack_id}>
              <strong>{r.title}</strong> <span className="badge badge-neutral">{r.ecosystem}</span>
              <div className="muted">{r.reason}</div>
              <button
                type="button"
                aria-label={`Adopt ${r.title}`}
                disabled={adopting[r.pack_id]}
                onClick={() => adopt(r.pack_id, r.title)}
              >
                Adopt
              </button>
            </li>
          ))}
        </ul>
      )}

      <div className="page-head">
        <h3>AI-drafted rules</h3>
        <button type="button" onClick={reloadDrafts}>
          Refresh
        </button>
      </div>
      <p className="muted">
        Drafting makes one AI call with the file tree and up to 12 redacted source files from the
        default-branch import (never a pull request). It needs the project&apos;s privacy mode set to full AI,
        an AI provider and a GitHub token on the server. Drafts are guidance only and stay disabled until
        you accept them.
      </p>
      <div>
        <button type="button" disabled={suggesting || polling} onClick={suggest}>
          Draft rules from this codebase
        </button>{" "}
        {polling && (
          <span className="marker" role="status">
            Queued
          </span>
        )}
      </div>
      <ErrorBox error={suggestError} />
      <ErrorBox error={drafts.error} />
      <ErrorBox error={decideError} />
      {drafts.loading && !drafts.data ? (
        <p>Loading…</p>
      ) : drafts.data && draftList.length === 0 ? (
        <p className="muted">No AI-drafted rules waiting for a decision.</p>
      ) : (
        <ul className="suggested-list">
          {draftList.map((r) => (
            <li key={r.id} data-testid={`suggested-${r.id}`}>
              <div>
                <span className="rule-key">{r.key}</span> <strong className="rule-title">{r.title}</strong>{" "}
                <span className="badge badge-neutral">{r.severity}</span>{" "}
                <span className="badge badge-neutral">{r.ecosystem}</span>
              </div>
              <div className="marker">{AI_LABEL}</div>
              {r.guidance ? <pre className="text-block">{r.guidance}</pre> : null}
              <button
                type="button"
                aria-label={`Accept ${r.key}`}
                disabled={deciding[r.id]}
                onClick={() => decide(r.id, true)}
              >
                Accept
              </button>{" "}
              <button
                type="button"
                aria-label={`Reject ${r.key}`}
                disabled={deciding[r.id]}
                onClick={() => decide(r.id, false)}
              >
                Reject
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
