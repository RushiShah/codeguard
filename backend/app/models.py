import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String,
    Text, UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class _Common:
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),  # distinct per insert, even within one transaction
    )


class Organization(_Common, Base):
    __tablename__ = "organizations"
    __table_args__ = (UniqueConstraint("name", name="uq_organizations_name"),)

    name: Mapped[str] = mapped_column(String(255))

    def __init__(self, **kw):
        kw.setdefault("id", uuid.uuid4())
        kw.setdefault("organization_id", kw["id"])
        super().__init__(**kw)


class Project(_Common, Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("privacy_mode in ('full_ai','tools_only')", name="ck_projects_privacy_mode"),
        CheckConstraint("source_type in ('github','zip')", name="ck_projects_source_type"),
    )

    name: Mapped[str] = mapped_column(String(255))
    source_type: Mapped[str] = mapped_column(String(16))
    github_repo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    privacy_mode: Mapped[str] = mapped_column(
        String(16), default="full_ai", server_default="full_ai"
    )
    review_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    pulls_etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    snapshots: Mapped[list["Snapshot"]] = relationship(back_populates="project")


class Snapshot(_Common, Base):
    __tablename__ = "snapshots"
    __table_args__ = (
        CheckConstraint("status in ('ready','failed')", name="ck_snapshots_status"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    source_ref: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16))
    stack: Mapped[dict] = mapped_column(JSON, default=dict)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)

    project: Mapped[Project] = relationship(back_populates="snapshots")
    files: Mapped[list["SnapshotFile"]] = relationship(
        back_populates="snapshot", order_by="SnapshotFile.path"
    )


class SnapshotFile(_Common, Base):
    __tablename__ = "snapshot_files"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "path", name="uq_snapshot_files_snapshot_id_path"),
    )

    snapshot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("snapshots.id"), index=True)
    path: Mapped[str] = mapped_column(String(1024))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    is_binary: Mapped[bool] = mapped_column(Boolean, default=False)

    snapshot: Mapped[Snapshot] = relationship(back_populates="files")


class PullRequest(_Common, Base):
    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint("project_id", "number", name="uq_pull_requests_project_id_number"),
        CheckConstraint("state in ('open','closed','merged')", name="ck_pull_requests_state"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(512))
    author: Mapped[str] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(16))
    draft: Mapped[bool] = mapped_column(Boolean, default=False)
    base_ref: Mapped[str] = mapped_column(String(255))
    head_ref: Mapped[str] = mapped_column(String(255))
    head_repo: Mapped[str] = mapped_column(String(255))
    html_url: Mapped[str] = mapped_column(String(512))
    latest_head_sha: Mapped[str] = mapped_column(String(40))


class PullRequestRevision(_Common, Base):
    __tablename__ = "pull_request_revisions"
    __table_args__ = (
        UniqueConstraint(
            "pull_request_id", "head_sha", name="uq_pull_request_revisions_pull_request_id_head_sha"
        ),
        CheckConstraint(
            "status in ('pending','ingesting','ready','failed')",
            name="ck_pull_request_revisions_status",
        ),
    )

    pull_request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pull_requests.id"), index=True)
    head_sha: Mapped[str] = mapped_column(String(40))
    base_sha: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("snapshots.id"), nullable=True, index=True
    )
    files_total: Mapped[int] = mapped_column(Integer, default=0)
    patches_truncated: Mapped[bool] = mapped_column(Boolean, default=False)


class PullRequestFile(_Common, Base):
    __tablename__ = "pull_request_files"
    __table_args__ = (
        UniqueConstraint("revision_id", "path", name="uq_pull_request_files_revision_id_path"),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    path: Mapped[str] = mapped_column(String(1024))
    previous_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    additions: Mapped[int] = mapped_column(Integer, default=0)
    deletions: Mapped[int] = mapped_column(Integer, default=0)
    patch: Mapped[str | None] = mapped_column(Text, nullable=True)
    patch_available: Mapped[bool] = mapped_column(Boolean, default=False)
    changed_ranges: Mapped[list] = mapped_column(JSON, default=list)


class RevisionAnalysis(_Common, Base):
    __tablename__ = "revision_analyses"
    __table_args__ = (
        UniqueConstraint("revision_id", name="uq_revision_analyses_revision_id"),
        CheckConstraint("status in ('ready','failed')", name="ck_revision_analyses_status"),
        CheckConstraint(
            "risk_level in ('low','medium','high','unknown')",
            name="ck_revision_analyses_risk_level",
        ),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk_level: Mapped[str] = mapped_column(String(16))
    risk_reasons: Mapped[list] = mapped_column(JSON, default=list)
    changed_symbols: Mapped[list] = mapped_column(JSON, default=list)
    impacts: Mapped[list] = mapped_column(JSON, default=list)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)


class ToolRun(_Common, Base):
    __tablename__ = "tool_runs"
    __table_args__ = (
        UniqueConstraint("revision_id", "tool", name="uq_tool_runs_revision_id_tool"),
        CheckConstraint(
            "status in ('ok','unavailable','timeout','failed','output_too_large')",
            name="ck_tool_runs_status",
        ),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    tool: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    findings_total: Mapped[int] = mapped_column(Integer)
    findings_stored: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Finding(_Common, Base):
    __tablename__ = "findings"
    __table_args__ = (
        UniqueConstraint("revision_id", "fingerprint", name="uq_findings_revision_id_fingerprint"),
        CheckConstraint(
            "severity in ('critical','high','medium','low','info')", name="ck_findings_severity"
        ),
        CheckConstraint("confidence in ('high','medium','low')", name="ck_findings_confidence"),
        CheckConstraint("source in ('tool_confirmed','ai_suspected')", name="ck_findings_source"),
        CheckConstraint(
            "triage in ('confirmed','likely_false_positive','unsure')", name="ck_findings_triage"
        ),
        Index("ix_findings_revision_id_in_diff", "revision_id", "in_diff"),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    tool: Mapped[str] = mapped_column(String(32))
    rule_id: Mapped[str] = mapped_column(String(255))
    severity: Mapped[str] = mapped_column(String(16))
    confidence: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(
        String(16), default="tool_confirmed", server_default="tool_confirmed"
    )
    title: Mapped[str] = mapped_column(String(512))
    description: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(String(1024))
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    snippet: Mapped[str] = mapped_column(Text)
    why: Mapped[str] = mapped_column(Text)
    suggested_fix: Mapped[str | None] = mapped_column(Text, nullable=True)
    in_diff: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    fingerprint: Mapped[str] = mapped_column(String(64))
    triage: Mapped[str | None] = mapped_column(String(24), nullable=True)
    triage_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class Review(_Common, Base):
    __tablename__ = "reviews"
    __table_args__ = (
        UniqueConstraint("revision_id", name="uq_reviews_revision_id"),
        CheckConstraint(
            "recommendation in ('request_changes','review_carefully','no_blocking_issues_found')",
            name="ck_reviews_recommendation",
        ),
        CheckConstraint(
            "ai_status in ('done','skipped_privacy','unavailable','failed','budget_exceeded',"
            "'disabled')",
            name="ck_reviews_ai_status",
        ),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    recommendation: Mapped[str] = mapped_column(String(32))
    recommendation_reasons: Mapped[list] = mapped_column(JSON, default=list)
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ai_status: Mapped[str] = mapped_column(String(24))
    # A category string only, never free text.
    ai_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_change_request: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    inputs_incomplete: Mapped[bool] = mapped_column(Boolean, default=False)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)


class Scan(_Common, Base):
    __tablename__ = "scans"
    __table_args__ = (
        CheckConstraint("status in ('queued','running','ready','failed')", name="ck_scans_status"),
        CheckConstraint(
            "ai_status in ('pending','done','skipped_privacy','disabled','budget_exceeded',"
            "'unavailable','failed')",
            name="ck_scans_ai_status",
        ),
        Index("ix_scans_project_id_created_at", "project_id", "created_at"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"))
    snapshot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("snapshots.id"))
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ai_status: Mapped[str] = mapped_column(String(24), default="pending", server_default="pending")
    ai_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    gaps: Mapped[list] = mapped_column(JSON, default=list)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)


class ScanToolRun(_Common, Base):
    __tablename__ = "scan_tool_runs"
    __table_args__ = (
        UniqueConstraint("scan_id", "tool", name="uq_scan_tool_runs_scan_id_tool"),
        CheckConstraint(
            "status in ('ok','unavailable','timeout','failed','output_too_large')",
            name="ck_scan_tool_runs_status",
        ),
    )

    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id"), index=True)
    tool: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    findings_total: Mapped[int] = mapped_column(Integer)
    findings_stored: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ScanFinding(_Common, Base):
    __tablename__ = "scan_findings"
    __table_args__ = (
        UniqueConstraint("scan_id", "fingerprint", name="uq_scan_findings_scan_id_fingerprint"),
        CheckConstraint(
            "severity in ('critical','high','medium','low','info')",
            name="ck_scan_findings_severity",
        ),
        CheckConstraint(
            "confidence in ('high','medium','low')", name="ck_scan_findings_confidence"
        ),
        CheckConstraint(
            "source in ('tool_confirmed','ai_suspected')", name="ck_scan_findings_source"
        ),
        CheckConstraint(
            "triage in ('confirmed','likely_false_positive','unsure')",
            name="ck_scan_findings_triage",
        ),
        Index("ix_scan_findings_scan_id_severity", "scan_id", "severity"),
    )

    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id"))
    tool: Mapped[str] = mapped_column(String(32))
    rule_id: Mapped[str] = mapped_column(String(255))
    severity: Mapped[str] = mapped_column(String(16))
    confidence: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(
        String(16), default="tool_confirmed", server_default="tool_confirmed"
    )
    title: Mapped[str] = mapped_column(String(512))
    description: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(String(1024))
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    snippet: Mapped[str] = mapped_column(Text)
    why: Mapped[str] = mapped_column(Text)
    suggested_fix: Mapped[str | None] = mapped_column(Text, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    triage: Mapped[str | None] = mapped_column(String(24), nullable=True)
    triage_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    hotspot_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)


class LlmUsage(_Common, Base):
    __tablename__ = "llm_usage"
    __table_args__ = (
        CheckConstraint("status in ('ok','error')", name="ck_llm_usage_status"),
        Index("ix_llm_usage_created_at", "created_at"),
    )

    revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pull_request_revisions.id"), nullable=True
    )
    scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id"), nullable=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))


class ReviewDraft(_Common, Base):
    __tablename__ = "review_drafts"
    __table_args__ = (UniqueConstraint("revision_id", name="uq_review_drafts_revision_id"),)

    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_request_revisions.id"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    # sha256 of the default text the draft started from.
    seeded_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PostedComment(_Common, Base):
    __tablename__ = "posted_comments"
    __table_args__ = (
        UniqueConstraint(
            "pull_request_id", "kind", "dedupe_key", name="uq_posted_comments_pr_kind_key"
        ),
        CheckConstraint("kind in ('summary','inline')", name="ck_posted_comments_kind"),
        CheckConstraint(
            "status in ('posted','failed','skipped')", name="ck_posted_comments_status"
        ),
    )

    pull_request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_requests.id"), index=True
    )
    revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pull_request_revisions.id"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    dedupe_key: Mapped[str] = mapped_column(String(128))
    github_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    # A fixed category string only, never free text.
    error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StandardRule(_Common, Base):
    __tablename__ = "standard_rules"
    __table_args__ = (
        CheckConstraint("kind in ('executable','guidance')", name="ck_standard_rules_kind"),
        CheckConstraint(
            "ecosystem in ('python','js_ts','php','dart')", name="ck_standard_rules_ecosystem"
        ),
        CheckConstraint(
            "severity in ('critical','high','medium','low','info')",
            name="ck_standard_rules_severity",
        ),
        CheckConstraint(
            "status in ('active','suggested','rejected')", name="ck_standard_rules_status"
        ),
        CheckConstraint(
            "origin in ('starter','custom','suggested')", name="ck_standard_rules_origin"
        ),
        CheckConstraint(
            "(kind = 'executable' AND semgrep_yaml IS NOT NULL) "
            "OR (kind = 'guidance' AND guidance IS NOT NULL)",
            name="ck_standard_rules_kind_fields",
        ),
        Index(
            "uq_standard_rules_org_key",
            "organization_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NULL"),
        ),
        Index(
            "uq_standard_rules_project_key",
            "project_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
    )

    # NULL project_id = organisation default.
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16))
    ecosystem: Mapped[str] = mapped_column(String(16))
    severity: Mapped[str] = mapped_column(String(16))
    guidance: Mapped[str | None] = mapped_column(Text, nullable=True)
    semgrep_yaml: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    origin: Mapped[str] = mapped_column(String(16))
    # Starter pack id the rule came from.
    pack: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class Job(_Common, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "kind in ('poll_project','ingest_revision','analyze_revision','run_tools',"
            "'review_revision','post_review','suggest_standards','scan_tools','scan_report')",
            name="ck_jobs_kind",
        ),
        CheckConstraint("status in ('queued','running','done','failed')", name="ck_jobs_status"),
        Index(
            "uq_jobs_active_kind_dedupe_key",
            "kind",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status in ('queued','running')"),
        ),
        Index("ix_jobs_status_run_after", "status", "run_after"),
    )

    kind: Mapped[str] = mapped_column(String(32))
    dedupe_key: Mapped[str] = mapped_column(String(255))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),
    )
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
