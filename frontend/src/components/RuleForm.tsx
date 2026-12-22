"use client";

import { useState } from "react";
import { ErrorBox } from "@/components/ErrorBox";
import { api } from "@/lib/api";
import type { Rule } from "@/lib/types";

// Mirrors backend/app/standards/rules.py and the field caps in backend/app/api/standards.py.
export const SEVERITIES = ["critical", "high", "medium", "low", "info"] as const;
export const ECOSYSTEMS = ["python", "js_ts", "php", "dart"] as const;
export const KINDS = ["executable", "guidance"] as const;
export const KEY_RE = /^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$/;
export const LIMITS = { key: 64, title: 120, guidance: 1500, yaml: 8000 } as const;

const KEY_MESSAGE =
  "Rule key must be 3-64 characters of a-z, 0-9, '.', '_' or '-', starting and ending with a letter or digit.";

type Kind = (typeof KINDS)[number];

/** Length in code points, as the backend (Python ``len``) counts. */
export function charCount(s: string): number {
  return Array.from(s).length;
}

interface Fields {
  key: string;
  title: string;
  kind: Kind;
  ecosystem: string;
  severity: string;
  guidance: string;
  yaml: string;
}

type Errors = Partial<Record<keyof Fields, string>>;

function tooLong(label: string, max: number): string {
  return `${label} is too long (at most ${max} characters).`;
}

/** Client-side checks; `forCreate` also requires the fields the backend needs to save. */
function check(f: Fields, forCreate: boolean): Errors {
  const e: Errors = {};
  if (charCount(f.key) > LIMITS.key) e.key = tooLong("Key", LIMITS.key);
  else if ((forCreate || f.key !== "") && (!KEY_RE.test(f.key) || f.key.includes(".."))) e.key = KEY_MESSAGE;
  if (charCount(f.title.trim()) > LIMITS.title) e.title = tooLong("Title", LIMITS.title);
  else if (forCreate && f.title.trim() === "") e.title = "Title is required.";
  if (f.kind === "guidance") {
    if (charCount(f.guidance) > LIMITS.guidance) e.guidance = tooLong("Guidance", LIMITS.guidance);
    else if (f.guidance.trim() === "") e.guidance = "Guidance text is required.";
  } else {
    if (charCount(f.yaml) > LIMITS.yaml) e.yaml = tooLong("Semgrep YAML", LIMITS.yaml);
    else if (f.yaml.trim() === "") e.yaml = "Semgrep YAML is required.";
  }
  return e;
}

const EMPTY: Fields = { key: "", title: "", kind: "executable", ecosystem: "python", severity: "medium", guidance: "", yaml: "" };

/** An active organisation rule's key and kind. */
export interface OrgRuleRef {
  key: string;
  kind: string;
}

type ValidateResult = { canonical: string | null } | undefined;

export function RuleForm({
  projectId,
  orgRules,
  onCreated,
}: {
  projectId: string | null;
  /** All active org rules (project scope); undefined while loading, which blocks Create. */
  orgRules?: OrgRuleRef[];
  onCreated: (r: Rule) => void;
}) {
  const [f, setF] = useState<Fields>(EMPTY);
  const [errors, setErrors] = useState<Errors>({});
  const [error, setError] = useState<Error | undefined>(undefined);
  const [busy, setBusy] = useState<"create" | "validate" | undefined>(undefined);
  const [validated, setValidated] = useState<ValidateResult>(undefined);
  const [confirming, setConfirming] = useState(false);

  // In project scope a new rule with an org rule's key shadows it for this project.
  const clash = projectId && orgRules ? orgRules.find((r) => r.key === f.key) : undefined;
  // Until the org rules are known a clash cannot be ruled out, so Create stays off.
  const clashUnknown = projectId !== null && orgRules === undefined;
  const dropsCheck = clash?.kind === "executable" && f.kind === "guidance";

  function set<K extends keyof Fields>(k: K, v: Fields[K]) {
    setF((old) => ({ ...old, [k]: v }));
    setValidated(undefined); // a result for different text would be stale
    setConfirming(false); // a confirmation was for different fields
  }

  async function validate() {
    if (busy) return;
    const errs = check(f, false);
    setErrors(errs);
    setError(undefined);
    setValidated(undefined);
    if (Object.keys(errs).length) return;
    const body: Record<string, unknown> = { kind: f.kind };
    if (f.key !== "") body.key = f.key;
    if (f.title.trim() !== "") body.title = f.title.trim();
    body.ecosystem = f.ecosystem;
    body.severity = f.severity;
    if (f.kind === "guidance") body.guidance = f.guidance;
    else body.semgrep_yaml = f.yaml;
    setBusy("validate");
    try {
      const res = await api.validateRule(body);
      setValidated({ canonical: res.canonical_yaml });
    } catch (err) {
      setError(err instanceof Error ? err : new Error("Request failed"));
    } finally {
      setBusy(undefined);
    }
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy || confirming || clashUnknown) return;
    const errs = check(f, true);
    setErrors(errs);
    setError(undefined);
    if (Object.keys(errs).length) return;
    if (clash) {
      setConfirming(true); // only the "Confirm replace" button may create it
      return;
    }
    await create();
  }

  async function create() {
    if (busy) return;
    setConfirming(false);
    const body: Record<string, unknown> = {};
    if (projectId) body.project_id = projectId;
    Object.assign(body, {
      key: f.key,
      title: f.title.trim(),
      kind: f.kind,
      ecosystem: f.ecosystem,
      severity: f.severity,
      guidance: f.kind === "guidance" ? f.guidance : null,
      semgrep_yaml: f.kind === "executable" ? f.yaml : null,
    });
    setBusy("create");
    try {
      const created = await api.createRule(body);
      setF(EMPTY);
      setValidated(undefined);
      onCreated(created);
    } catch (err) {
      setError(err instanceof Error ? err : new Error("Request failed"));
    } finally {
      setBusy(undefined);
    }
  }

  const fieldError = (k: keyof Fields) => errors[k] && <p className="field-error">{errors[k]}</p>;

  return (
    <form onSubmit={submit} noValidate className="rule-form">
      <h2>New rule {projectId ? "(this project)" : "(organisation)"}</h2>
      <ErrorBox error={error} />
      <fieldset disabled={busy === "create"} className="plain-fieldset">
        <p>
          <label>
            Key <input value={f.key} onChange={(e) => set("key", e.target.value)} />
          </label>{" "}
          <span className="marker">
            {charCount(f.key)}/{LIMITS.key}
          </span>
        </p>
        {fieldError("key")}
        {clash && (
          <p className="banner banner-warn" role="status">
            This key exists in the organisation; your rule will replace it for this project.
            {dropsCheck && " This removes the tool-confirmed check for this project."}
          </p>
        )}
        <p>
          <label>
            Title <input value={f.title} onChange={(e) => set("title", e.target.value)} />
          </label>{" "}
          <span className="marker">
            {charCount(f.title.trim())}/{LIMITS.title}
          </span>
        </p>
        {fieldError("title")}
        <p>
          <label>
            Kind{" "}
            <select value={f.kind} onChange={(e) => set("kind", e.target.value as Kind)}>
              {KINDS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>{" "}
          <label>
            Ecosystem{" "}
            <select value={f.ecosystem} onChange={(e) => set("ecosystem", e.target.value)}>
              {ECOSYSTEMS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>{" "}
          <label>
            Severity{" "}
            <select value={f.severity} onChange={(e) => set("severity", e.target.value)}>
              {SEVERITIES.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>
        </p>
        {f.kind === "guidance" ? (
          <>
            <label>
              Guidance ({charCount(f.guidance)}/{LIMITS.guidance})
              <textarea className="draft-text" rows={6} value={f.guidance} onChange={(e) => set("guidance", e.target.value)} />
            </label>
            {fieldError("guidance")}
          </>
        ) : (
          <>
            <label>
              Semgrep YAML ({charCount(f.yaml)}/{LIMITS.yaml})
              <textarea
                className="draft-text"
                rows={10}
                spellCheck={false}
                value={f.yaml}
                onChange={(e) => set("yaml", e.target.value)}
              />
            </label>
            {fieldError("yaml")}
          </>
        )}
        <div className="draft-bar">
          <button type="button" onClick={validate} disabled={busy !== undefined}>
            Validate
          </button>
          <button type="submit" disabled={busy !== undefined || confirming || clashUnknown}>
            Create rule
          </button>
          {confirming && (
            <span className="confirm-box">
              <button type="button" onClick={create} disabled={busy !== undefined}>
                Confirm replace
              </button>{" "}
              <button type="button" onClick={() => setConfirming(false)}>
                Cancel create
              </button>
            </span>
          )}
        </div>
      </fieldset>
      {validated &&
        (validated.canonical !== null ? (
          <div>
            <p className="muted">Valid. This is the exact file that will run:</p>
            <pre data-testid="canonical-yaml" className="text-block">
              {validated.canonical}
            </pre>
          </div>
        ) : (
          <p className="muted">Valid guidance rule.</p>
        ))}
    </form>
  );
}
