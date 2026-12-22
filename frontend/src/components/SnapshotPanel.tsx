"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { ApiError, api } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { Project, Snapshot } from "@/lib/types";

function SnapshotBody({ project }: { project: Project }) {
  const router = useRouter();
  const list = useApi(() => api.snapshots(project.id), [project.id]);
  const [added, setAdded] = useState<Snapshot[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const [ref, setRef] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error | undefined>(undefined);
  const inputRef = useRef<HTMLInputElement>(null);
  const busyRef = useRef(false);

  const loaded = list.data ?? [];
  const rows = [...added.filter((a) => !loaded.some((s) => s.id === a.id)), ...loaded];

  async function guarded(fn: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError(undefined);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e : new Error("Request failed"));
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }

  const upload = () =>
    file &&
    guarded(async () => {
      const snap = await api.uploadZip(project.id, file);
      setAdded((a) => [snap, ...a]);
      setFile(null);
      if (inputRef.current) inputRef.current.value = "";
    });
  const fromGithub = () =>
    guarded(async () => {
      const trimmed = ref.trim();
      const snap = await api.snapshotFromGithub(project.id, trimmed === "" ? undefined : trimmed);
      setAdded((a) => [snap, ...a]);
    });
  const scan = (s: Snapshot) =>
    guarded(async () => {
      const created = await api.createScan(project.id, s.id);
      router.push(`/scans/${created.id}`);
    });

  const conflict = error instanceof ApiError && error.status === 409;

  return (
    <div>
      {project.source_type === "zip" && (
        <div>
          <label>
            ZIP file{" "}
            <input
              ref={inputRef}
              type="file"
              accept=".zip,application/zip"
              onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            />
          </label>{" "}
          <button type="button" disabled={!file || busy} onClick={upload}>
            {busy && file ? "Uploading…" : "Upload ZIP"}
          </button>
        </div>
      )}
      {project.source_type === "github" && (
        <div>
          <label>
            Ref (optional){" "}
            <input type="text" value={ref} onChange={(e) => setRef(e.target.value)} />
          </label>{" "}
          <button type="button" disabled={busy} onClick={fromGithub}>
            Snapshot from GitHub
          </button>
        </div>
      )}
      <ErrorBox error={error} />
      {conflict && <Link href="/scans">View scans</Link>}
      <ErrorBox error={list.error} />
      {list.loading && !list.data ? (
        <p>Loading…</p>
      ) : list.data && rows.length === 0 ? (
        <p>No snapshots yet.</p>
      ) : (
        rows.length > 0 && (
          <>
            <ul>
              {rows.map((s) => (
                <li key={s.id}>
                  <span>{s.source_ref}</span> <span className="marker">{s.file_count} files</span>
                  <span className="marker">{s.total_bytes} bytes</span>
                  <span className="marker">{s.created_at}</span>
                  <button type="button" disabled={busy} onClick={() => scan(s)}>
                    Scan this snapshot
                  </button>
                </li>
              ))}
            </ul>
            <Link href="/scans">Scans</Link>
          </>
        )
      )}
    </div>
  );
}

export function SnapshotPanel({ project }: { project: Project }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="snapshot-panel">
      <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        Snapshots
      </button>
      {open && <SnapshotBody project={project} />}
    </div>
  );
}
