"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { ProjectForm } from "@/components/ProjectForm";
import { SnapshotPanel } from "@/components/SnapshotPanel";
import { api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { Project } from "@/lib/types";

const PRIVACY_NOTE: Record<string, string> = {
  full_ai: "Code may be sent to the AI provider for review.",
  tools_only: "Nothing leaves your machine; only local tools run.",
};

export default function ProjectsPage() {
  const projects = useApi(api.projects, []);
  const [added, setAdded] = useState<Project[]>([]);
  const [overrides, setOverrides] = useState<Record<string, Project>>({});
  const [queued, setQueued] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [actionError, setActionError] = useState<Error | undefined>(undefined);

  // Fresh server data supersedes local additions/overrides.
  useEffect(() => {
    if (projects.data) {
      setAdded([]);
      setOverrides({});
    }
  }, [projects.data]);

  const rows = [...(projects.data ?? []), ...added.filter((a) => !(projects.data ?? []).some((p) => p.id === a.id))].map(
    (p) => overrides[p.id] ?? p,
  );

  function refresh() {
    setQueued({});
    setActionError(undefined);
    projects.reload();
  }

  async function run(id: string, fn: () => Promise<void>) {
    if (busy[id]) return;
    setBusy((b) => ({ ...b, [id]: true }));
    setActionError(undefined);
    try {
      await fn();
    } catch (e) {
      setActionError(e instanceof Error ? e : new Error("Request failed"));
    } finally {
      setBusy((b) => ({ ...b, [id]: false }));
    }
  }

  const toggle = (p: Project) =>
    run(p.id, async () => {
      const updated = await api.setReviewEnabled(p.id, !p.review_enabled);
      setOverrides((o) => ({ ...o, [p.id]: updated }));
    });
  const poll = (p: Project) =>
    run(p.id, async () => {
      await api.poll(p.id);
      setQueued((q) => ({ ...q, [p.id]: true }));
    });

  return (
    <div>
      <div className="page-head">
        <h1>Projects</h1>
        <button type="button" onClick={refresh}>
          Refresh
        </button>
      </div>
      <ErrorBox error={projects.error} />
      <ErrorBox error={actionError} />
      {projects.loading && !projects.data ? (
        <p>Loading…</p>
      ) : projects.data && rows.length === 0 ? (
        <p>No projects yet. Add a GitHub project below.</p>
      ) : (
        <ul className="poll-list">
          {rows.map((p) => {
            const github = p.source_type === "github";
            return (
              <li key={p.id}>
                <strong>{p.name}</strong> <span className="marker">{p.source_type}</span>
                {p.github_repo && <span className="marker">{p.github_repo}</span>}
                <span className="badge badge-neutral">{p.privacy_mode}</span>{" "}
                <span className="marker">{PRIVACY_NOTE[p.privacy_mode] ?? ""}</span>
                {github && (
                  <>
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`Review enabled: ${p.name}`}
                        checked={p.review_enabled}
                        disabled={busy[p.id]}
                        onChange={() => toggle(p)}
                      />{" "}
                      Review {p.review_enabled ? "on" : "off"}
                    </label>{" "}
                    {queued[p.id] ? (
                      <span className="marker">Queued</span>
                    ) : (
                      <button
                        type="button"
                        aria-label={`Poll now: ${p.name}`}
                        disabled={busy[p.id] || !p.review_enabled}
                        onClick={() => poll(p)}
                      >
                        Poll now
                      </button>
                    )}{" "}
                  </>
                )}
                <Link href={`/standards?project=${p.id}`} aria-label={`Standards: ${p.name}`}>
                  Standards
                </Link>
                <SnapshotPanel project={p} />
              </li>
            );
          })}
        </ul>
      )}
      <ProjectForm onCreated={(p) => setAdded((a) => [...a, p])} />
    </div>
  );
}
