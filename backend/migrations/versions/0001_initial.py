"""initial

Revision ID: 0001
Revises:
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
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


def upgrade() -> None:
    op.create_table("organizations", *_common(), sa.Column("name", sa.String(255), nullable=False))
    op.create_index("ix_organizations_organization_id", "organizations", ["organization_id"])

    op.create_table(
        "projects",
        *_common(),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("source_type", sa.String(16), nullable=False),
        sa.Column("github_repo", sa.String(255), nullable=True),
        sa.Column("privacy_mode", sa.String(16), nullable=False, server_default="full_ai"),
        sa.CheckConstraint("privacy_mode in ('full_ai','tools_only')", name="ck_projects_privacy_mode"),
        sa.CheckConstraint("source_type in ('github','zip')", name="ck_projects_source_type"),
    )
    op.create_index("ix_projects_organization_id", "projects", ["organization_id"])

    op.create_table(
        "snapshots",
        *_common(),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source_ref", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stack", sa.JSON(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("total_bytes", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("status in ('ready','failed')", name="ck_snapshots_status"),
    )
    op.create_index("ix_snapshots_organization_id", "snapshots", ["organization_id"])
    op.create_index("ix_snapshots_project_id", "snapshots", ["project_id"])

    op.create_table(
        "snapshot_files",
        *_common(),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("snapshots.id"), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("is_binary", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("snapshot_id", "path", name="uq_snapshot_files_snapshot_id_path"),
    )
    op.create_index("ix_snapshot_files_organization_id", "snapshot_files", ["organization_id"])
    op.create_index("ix_snapshot_files_snapshot_id", "snapshot_files", ["snapshot_id"])


def downgrade() -> None:
    op.drop_table("snapshot_files")
    op.drop_table("snapshots")
    op.drop_table("projects")
    op.drop_table("organizations")
