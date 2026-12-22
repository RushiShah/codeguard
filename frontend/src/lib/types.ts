// Mirrors backend/app/api/{pulls,projects,standards,inbox}.py.
// uuids and datetimes are ISO strings. AI-generated text is untrusted.

export type Severity = "critical" | "high" | "medium" | "low" | "info";
export type RecommendationValue =
  | "request_changes"
  | "review_carefully"
  | "no_blocking_issues_found";
export type FindingSource = "tool_confirmed" | "ai_suspected";

export interface Project {
  id: string;
  name: string;
  source_type: "github" | "zip" | string;
  github_repo: string | null;
  privacy_mode: "full_ai" | "tools_only" | string;
  review_enabled: boolean;
  created_at: string;
}

export interface InboxItem {
  pull_id: string;
  project_id: string;
  project_name: string;
  number: number;
  title: string;
  author: string;
  draft: boolean;
  html_url: string;
  latest_head_sha: string;
  revision_id: string | null;
  revision_status: string | null;
  recommendation: RecommendationValue | null;
  risk_level: string | null;
  ai_status: string | null;
  has_draft: boolean;
  posted: boolean;
}

export interface PullSummary {
  id: string;
  number: number;
  title: string;
  author: string;
  state: string;
  draft: boolean;
  base_ref: string;
  head_ref: string;
  head_repo: string;
  html_url: string;
  latest_head_sha: string;
  latest_revision_status: string | null;
}

export interface Revision {
  id: string;
  head_sha: string;
  base_sha: string;
  status: string;
  error: string | null;
  snapshot_id: string | null;
  files_total: number;
  patches_truncated: boolean;
  created_at: string;
}

export interface PullDetail extends PullSummary {
  revisions: Revision[];
}

export interface ChangedFile {
  path: string;
  previous_path: string | null;
  status: string;
  additions: number;
  deletions: number;
  patch_available: boolean;
  changed_ranges: unknown[];
  patch?: string | null;
}

export interface Analysis {
  revision_id: string;
  status: string;
  risk_level: string;
  risk_reasons: unknown[];
  changed_symbols: unknown[];
  impacts: unknown[];
  stats: Record<string, unknown>;
  created_at: string;
}

export interface Finding {
  id: string;
  tool: string;
  rule_id: string;
  severity: Severity;
  confidence: string;
  source: FindingSource;
  title: string;
  description: string;
  path: string;
  start_line: number;
  end_line: number;
  snippet: string;
  why: string;
  suggested_fix: string | null;
  in_diff: boolean;
  triage: string | null;
  triage_note: string | null;
}

export interface FindingsPage {
  items: Finding[];
  total: number;
}

export interface Review {
  revision_id: string;
  recommendation: RecommendationValue;
  recommendation_reasons: unknown[];
  risk_level: string | null;
  ai_status: string;
  ai_error: string | null;
  ai_model: string | null;
  ai_summary: string | null;
  ai_change_request: string | null;
  inputs_incomplete: boolean;
  input_tokens: number;
  output_tokens: number;
  stats: Record<string, unknown>;
  created_at: string;
  counts: Record<string, Record<string, number>>;
}

export interface ToolRun {
  tool: string;
  status: string;
  duration_ms: number;
  findings_total: number;
  findings_stored: number;
  error: string | null;
}

export interface Draft {
  body: string;
  is_default: boolean;
  updated_at: string | null;
}

export interface InlineItem {
  finding_id: string;
  path: string;
  line: number;
  severity: string;
  title: string;
  body: string;
  eligible: boolean;
  selected: boolean;
  reason: string | null;
}

export interface Preview {
  summary_body: string;
  inline: InlineItem[];
  preview_hash: string;
  write_enabled: boolean;
  head_sha: string;
  warnings: string[];
}

export interface PostedSummary {
  status: string;
  github_comment_id: number | null;
  posted_at: string | null;
  error: string | null;
}

export interface PostedInline {
  finding_id: string | null;
  path: string | null;
  line: number | null;
  status: string;
  error: string | null;
}

export interface PostJob {
  status: string;
  last_error: string | null;
  updated_at: string;
}

export interface PostedStatus {
  summary: PostedSummary | null;
  inline: PostedInline[];
  last_job: PostJob | null;
}

export interface Rule {
  id: string;
  project_id: string | null;
  key: string;
  title: string;
  kind: "executable" | "guidance" | string;
  ecosystem: string;
  severity: string;
  guidance: string | null;
  semgrep_yaml: string | null;
  enabled: boolean;
  status: "active" | "suggested" | "rejected" | string;
  origin: string;
  pack: string | null;
  updated_at: string;
  scope: string | null;
}

export interface PackSummary {
  id: string;
  ecosystem: string;
  title: string;
  description: string;
  rule_count: number;
  executable_count: number;
}

export interface PackRecommendation {
  pack_id: string;
  ecosystem: string;
  title: string;
  reason: string;
}

/** Response of endpoints that enqueue a job (approve, suggest, poll). */
export interface QueuedResult {
  queued: boolean;
  job_id?: string;
}
