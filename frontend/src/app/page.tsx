"use client";

import Link from "next/link";
import { useState } from "react";
import { InboxTable } from "@/components/InboxTable";
import { ErrorBox } from "@/components/ErrorBox";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";

export default function Home() {
  const inbox = useApi(api.inbox, []);
  const projects = useApi(api.projects, []);
  const [queued, setQueued] = useState<Record<string, boolean>>({});
  const [pollError, setPollError] = useState<Error | undefined>(undefined);

  async function poll(id: string) {
    setPollError(undefined);
    try {
      await api.poll(id);
      setQueued((q) => ({ ...q, [id]: true }));
    } catch (e) {
      setPollError(e instanceof Error ? e : new Error("Request failed"));
    }
  }

  const pollable = (projects.data ?? []).filter((p) => p.source_type === "github" && p.review_enabled);
  const loading = inbox.loading || projects.loading;
  const items = inbox.data ?? [];

  return (
    <div>
      <div className="page-head">
        <h1>Inbox</h1>
        <button type="button" onClick={() => { inbox.reload(); projects.reload(); }}>
          Refresh
        </button>
      </div>
      <ErrorBox error={inbox.error} />
      <ErrorBox error={projects.error} />
      <ErrorBox error={pollError} />
      {pollable.length > 0 && (
        <ul className="poll-list">
          {pollable.map((p) => (
            <li key={p.id}>
              <span>{p.name}</span>{" "}
              {queued[p.id] ? (
                <span className="marker">Queued</span>
              ) : (
                <button type="button" aria-label={`Poll now: ${p.name}`} onClick={() => poll(p.id)}>
                  Poll now
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {loading && !inbox.data ? (
        <p>Loading…</p>
      ) : inbox.error ? null : items.length > 0 ? (
        <InboxTable items={items} />
      ) : projects.data && projects.data.length === 0 ? (
        <p>
          No projects yet. Add one on the <Link href="/projects">Projects</Link> page.
        </p>
      ) : projects.data ? (
        <p>No open pull requests</p>
      ) : null}
    </div>
  );
}
