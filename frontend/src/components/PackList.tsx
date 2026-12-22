"use client";

import { useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";

/** Starter packs. Adopting copies a pack's rules into the organisation defaults, only on click. */
export function PackList({ onAdopted }: { onAdopted: () => void }) {
  const packs = useApi(api.packs, []);
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [results, setResults] = useState<Record<string, { created: number; skipped: number }>>({});
  const [error, setError] = useState<Error | undefined>(undefined);

  async function adopt(packId: string) {
    if (busy[packId]) return;
    setBusy((b) => ({ ...b, [packId]: true }));
    setError(undefined);
    try {
      const res = await api.adoptPack(packId);
      setResults((r) => ({ ...r, [packId]: res }));
      onAdopted();
    } catch (e) {
      setError(e instanceof Error ? e : new Error("Request failed"));
    } finally {
      setBusy((b) => ({ ...b, [packId]: false }));
    }
  }

  return (
    <section>
      <h2>Starter packs</h2>
      <p className="muted">Adopting a pack copies its rules into the organisation defaults. Existing keys are skipped.</p>
      <ErrorBox error={packs.error} />
      <ErrorBox error={error} />
      {packs.loading && !packs.data ? (
        <p>Loading…</p>
      ) : packs.data && packs.data.length === 0 ? (
        <p>No starter packs available.</p>
      ) : (
        <ul className="pack-list">
          {(packs.data ?? []).map((p) => {
            const r = results[p.id];
            return (
              <li key={p.id}>
                <strong>{p.title}</strong> <span className="badge badge-neutral">{p.ecosystem}</span>{" "}
                <span className="marker">
                  {p.rule_count} rules, {p.executable_count} executable
                </span>
                <div className="muted">{p.description}</div>
                <button
                  type="button"
                  aria-label={`Adopt ${p.title}`}
                  disabled={busy[p.id]}
                  onClick={() => adopt(p.id)}
                >
                  Adopt
                </button>{" "}
                {r && (
                  <span className="marker" role="status">
                    Created {r.created}, skipped {r.skipped}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
