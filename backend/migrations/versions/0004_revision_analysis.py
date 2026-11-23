"""revision analysis

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_OLD_KINDS = "kind in ('poll_project','ingest_revision')"
_NEW_KINDS = "kind in ('poll_project','ingest_revision','analyze_revision')"


def _common():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "revision_analyses",
        *_common(),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_request_revisions.id"),
            nullable=False,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("risk_level", sa.String(16), nullable=False),
        sa.Column("risk_reasons", sa.JSON(), nullable=False),
        sa.Column("changed_symbols", sa.JSON(), nullable=False),
        sa.Column("impacts", sa.JSON(), nullable=False),
        sa.Column("stats", sa.JSON(), nullable=False),
        sa.UniqueConstraint("revision_id", name="uq_revision_analyses_revision_id"),
        sa.CheckConstraint("status in ('ready','failed')", name="ck_revision_analyses_status"),
        sa.CheckConstraint(
            "risk_level in ('low','medium','high','unknown')",
            name="ck_revision_analyses_risk_level",
        ),
    )
    op.create_index(
        "ix_revision_analyses_organization_id", "revision_analyses", ["organization_id"]
    )
    op.create_index("ix_revision_analyses_revision_id", "revision_analyses", ["revision_id"])

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold analyze_revision jobs; they are meaningless without
    # the analysis table anyway.
    op.execute("DELETE FROM jobs WHERE kind = 'analyze_revision'")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.drop_index("ix_revision_analyses_revision_id", table_name="revision_analyses")
    op.drop_index("ix_revision_analyses_organization_id", table_name="revision_analyses")
    op.drop_table("revision_analyses")
