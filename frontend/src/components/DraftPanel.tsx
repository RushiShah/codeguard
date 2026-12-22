"use client";

import { useEffect, useRef, useState } from "react";
import { ErrorBox } from "./ErrorBox";
import { ApiError, api } from "@/lib/api";
import { useApi } from "@/lib/useApi";

/** Mirrors backend/app/api/pulls.py DRAFT_MAX_CHARS (checked after stripping). */
export const DRAFT_MAX_CHARS = 20000;

/** The backend's DraftIn rule, applied client-side. Returns an error message or null. */
export function draftProblem(body: string): string | null {
  const v = body.trim();
  if (!v) return "The draft must not be empty.";
  if (v.length > DRAFT_MAX_CHARS) return `The draft must be at most ${DRAFT_MAX_CHARS} characters.`;
  if (v.includes("\u0000")) return "The draft must not contain NUL characters.";
  return null;
}

export function DraftPanel({
  revisionId,
  onSaved,
  onDirtyChange,
}: {
  revisionId: string;
  onSaved: () => void;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const draft = useApi(() => api.draft(revisionId), [revisionId]);
  const [edit, setEdit] = useState<string | null>(null);
  const [savedBody, setSavedBody] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<ApiError | undefined>(undefined);
  const savingRef = useRef(false);

  const baseline = savedBody ?? draft.data?.body ?? "";
  const text = edit ?? baseline;
  const dirty = edit !== null && edit !== baseline;
  const problem = draft.data ? draftProblem(text) : null;

  const dirtyCb = useRef(onDirtyChange);
  dirtyCb.current = onDirtyChange;
  useEffect(() => {
    dirtyCb.current?.(dirty);
  }, [dirty]);

  async function save() {
    if (savingRef.current || problem !== null || !draft.data) return;
    savingRef.current = true;
    setSaving(true);
    setSaveError(undefined);
    try {
      const res = await api.saveDraft(revisionId, { body: text });
      setSavedBody(res.body);
      setEdit(null);
      onSaved();
    } catch (e) {
      setSaveError(e instanceof ApiError ? e : new ApiError(0, "Request failed"));
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  if (draft.error) {
    return (
      <section className="draft-panel">
        <h2>Draft change request</h2>
        <ErrorBox error={draft.error} />
      </section>
    );
  }
  if (!draft.data) return <p>Loading draft…</p>;

  const isDefault = savedBody === null && draft.data.is_default;
  return (
    <section className="draft-panel">
      <h2>Draft change request</h2>
      {isDefault && (
        <p className="muted">Default text: generated from the review. Edit and save it to use your own words.</p>
      )}
      <textarea
        aria-label="Draft change request"
        className="draft-text"
        rows={12}
        value={text}
        disabled={saving}
        onChange={(e) => setEdit(e.target.value)}
      />
      <div className="draft-bar">
        <button type="button" onClick={save} disabled={saving || problem !== null}>
          {saving ? "Saving…" : "Save draft"}
        </button>{" "}
        {dirty && <span className="unsaved">Unsaved changes</span>}{" "}
        <span className="muted">
          {text.trim().length} / {DRAFT_MAX_CHARS}
        </span>
      </div>
      {problem && <p className="field-error">{problem}</p>}
      <ErrorBox error={saveError} />
    </section>
  );
}
