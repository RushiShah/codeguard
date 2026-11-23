"""pr intake

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _common():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _uuid_fk(name, target, nullable=False):
    return sa.Column(name, postgresql.UUID(as_uuid=True), sa.ForeignKey(target), nullable=nullable)


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("review_enabled", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column("projects", sa.Column("pulls_etag", sa.String(255), nullable=True))
    op.add_column(
        "projects", sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        "pull_requests",
        *_common(),
        _uuid_fk("project_id", "projects.id"),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("author", sa.String(255), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("draft", sa.Boolean(), nullable=False),
        sa.Column("base_ref", sa.String(255), nullable=False),
        sa.Column("head_ref", sa.String(255), nullable=False),
        sa.Column("head_repo", sa.String(255), nullable=False),
        sa.Column("html_url", sa.String(512), nullable=False),
        sa.Column("latest_head_sha", sa.String(40), nullable=False),
        sa.UniqueConstraint("project_id", "number", name="uq_pull_requests_project_id_number"),
        sa.CheckConstraint("state in ('open','closed','merged')", name="ck_pull_requests_state"),
    )
    op.create_index("ix_pull_requests_organization_id", "pull_requests", ["organization_id"])
    op.create_index("ix_pull_requests_project_id", "pull_requests", ["project_id"])

    op.create_table(
        "pull_request_revisions",
        *_common(),
        _uuid_fk("pull_request_id", "pull_requests.id"),
        sa.Column("head_sha", sa.String(40), nullable=False),
        sa.Column("base_sha", sa.String(40), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        _uuid_fk("snapshot_id", "snapshots.id", nullable=True),
        sa.Column("files_total", sa.Integer(), nullable=False),
        sa.Column("patches_truncated", sa.Boolean(), nullable=False),
        sa.UniqueConstraint(
            "pull_request_id", "head_sha", name="uq_pull_request_revisions_pull_request_id_head_sha"
        ),
        sa.CheckConstraint(
            "status in ('pending','ingesting','ready','failed')",
            name="ck_pull_request_revisions_status",
        ),
    )
    op.create_index(
        "ix_pull_request_revisions_organization_id", "pull_request_revisions", ["organization_id"]
    )
    op.create_index(
        "ix_pull_request_revisions_pull_request_id", "pull_request_revisions", ["pull_request_id"]
    )
    op.create_index(
        "ix_pull_request_revisions_snapshot_id", "pull_request_revisions", ["snapshot_id"]
    )

    op.create_table(
        "pull_request_files",
        *_common(),
        _uuid_fk("revision_id", "pull_request_revisions.id"),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("previous_path", sa.String(1024), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("additions", sa.Integer(), nullable=False),
        sa.Column("deletions", sa.Integer(), nullable=False),
        sa.Column("patch", sa.Text(), nullable=True),
        sa.Column("patch_available", sa.Boolean(), nullable=False),
        sa.Column("changed_ranges", sa.JSON(), nullable=False),
        sa.UniqueConstraint("revision_id", "path", name="uq_pull_request_files_revision_id_path"),
    )
    op.create_index(
        "ix_pull_request_files_organization_id", "pull_request_files", ["organization_id"]
    )
    op.create_index("ix_pull_request_files_revision_id", "pull_request_files", ["revision_id"])

    op.create_table(
        "jobs",
        *_common(),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("dedupe_key", sa.String(255), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column(
            "run_after", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.CheckConstraint("kind in ('poll_project','ingest_revision')", name="ck_jobs_kind"),
        sa.CheckConstraint("status in ('queued','running','done','failed')", name="ck_jobs_status"),
    )
    op.create_index("ix_jobs_organization_id", "jobs", ["organization_id"])
    op.create_index("ix_jobs_status_run_after", "jobs", ["status", "run_after"])
    op.create_index(
        "uq_jobs_active_kind_dedupe_key",
        "jobs",
        ["kind", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("status in ('queued','running')"),
    )


def downgrade() -> None:
    op.drop_table("jobs")
    op.drop_table("pull_request_files")
    op.drop_table("pull_request_revisions")
    op.drop_table("pull_requests")
    op.drop_column("projects", "last_polled_at")
    op.drop_column("projects", "pulls_etag")
    op.drop_column("projects", "review_enabled")
