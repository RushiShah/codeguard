"use client";

import { useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { api } from "@/lib/api";
import type { Project } from "@/lib/types";

const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

export function validRepo(repo: string): boolean {
  if (repo.length > 255 || !REPO_RE.test(repo)) return false;
  return repo.split("/").every((s) => s !== "." && s !== "..");
}

export function ProjectForm({ onCreated }: { onCreated: (p: Project) => void }) {
  const [name, setName] = useState("");
  const [repo, setRepo] = useState("");
  const [privacy, setPrivacy] = useState<"full_ai" | "tools_only">("full_ai");
  const [nameError, setNameError] = useState<string | undefined>(undefined);
  const [repoError, setRepoError] = useState<string | undefined>(undefined);
  const [error, setError] = useState<Error | undefined>(undefined);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    const n = name.trim();
    const r = repo.trim();
    const nErr = n.length < 1 || n.length > 255 ? "Name is required (1-255 characters)" : undefined;
    const rErr = validRepo(r) ? undefined : "Enter the repository as owner/repo (letters, digits, _ . -)";
    setNameError(nErr);
    setRepoError(rErr);
    setError(undefined);
    if (nErr || rErr) return;
    setBusy(true);
    try {
      const p = await api.createProject({ name: n, source_type: "github", github_repo: r, privacy_mode: privacy });
      setName("");
      setRepo("");
      onCreated(p);
    } catch (err) {
      setError(err instanceof Error ? err : new Error("Request failed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} noValidate>
      <h2>Add GitHub project</h2>
      <ErrorBox error={error} />
      <p>
        <label>
          Name <input value={name} maxLength={255} onChange={(e) => setName(e.target.value)} />
        </label>
      </p>
      {nameError && <p className="field-error">{nameError}</p>}
      <p>
        <label>
          Repository (owner/repo) <input value={repo} maxLength={255} onChange={(e) => setRepo(e.target.value)} />
        </label>
      </p>
      {repoError && <p className="field-error">{repoError}</p>}
      <p>
        <label>
          Privacy mode{" "}
          <select value={privacy} onChange={(e) => setPrivacy(e.target.value as "full_ai" | "tools_only")}>
            <option value="full_ai">full_ai</option>
            <option value="tools_only">tools_only</option>
          </select>
        </label>
      </p>
      <button type="submit" disabled={busy}>
        Add project
      </button>
    </form>
  );
}
