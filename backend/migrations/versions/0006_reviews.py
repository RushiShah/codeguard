"""reviews and llm usage

Revision ID: 0006
Revises: 0005
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_OLD_KINDS = "kind in ('poll_project','ingest_revision','analyze_revision','run_tools')"
_NEW_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision')"
)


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
        "reviews",
        *_common(),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_request_revisions.id"),
            nullable=False,
        ),
        sa.Column("recommendation", sa.String(32), nullable=False),
        sa.Column("recommendation_reasons", sa.JSON(), nullable=False),
        sa.Column("risk_level", sa.String(16), nullable=True),
        sa.Column("ai_status", sa.String(24), nullable=False),
        sa.Column("ai_error", sa.String(64), nullable=True),
        sa.Column("ai_model", sa.String(64), nullable=True),
        sa.Column("ai_summary", sa.Text(), nullable=True),
        sa.Column("ai_change_request", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("inputs_incomplete", sa.Boolean(), nullable=False),
        sa.Column("stats", sa.JSON(), nullable=False),
        sa.UniqueConstraint("revision_id", name="uq_reviews_revision_id"),
        sa.CheckConstraint(
            "recommendation in ('request_changes','review_carefully','no_blocking_issues_found')",
            name="ck_reviews_recommendation",
        ),
        sa.CheckConstraint(
            "ai_status in ('done','skipped_privacy','unavailable','failed','budget_exceeded',"
            "'disabled')",
            name="ck_reviews_ai_status",
        ),
    )
    op.create_index("ix_reviews_organization_id", "reviews", ["organization_id"])
    op.create_index("ix_reviews_revision_id", "reviews", ["revision_id"])

    op.create_table(
        "llm_usage",
        *_common(),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_request_revisions.id"),
            nullable=True,
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.CheckConstraint("status in ('ok','error')", name="ck_llm_usage_status"),
    )
    op.create_index("ix_llm_usage_organization_id", "llm_usage", ["organization_id"])
    op.create_index("ix_llm_usage_created_at", "llm_usage", ["created_at"])

    op.add_column("findings", sa.Column("triage", sa.String(24), nullable=True))
    op.add_column("findings", sa.Column("triage_note", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_findings_triage",
        "findings",
        "triage in ('confirmed','likely_false_positive','unsure')",
    )

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold review_revision jobs, and AI findings (and their
    # triage) only make sense alongside the review tables.
    op.execute("DELETE FROM jobs WHERE kind = 'review_revision'")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.execute("DELETE FROM findings WHERE source = 'ai_suspected'")
    op.drop_constraint("ck_findings_triage", "findings", type_="check")
    op.drop_column("findings", "triage_note")
    op.drop_column("findings", "triage")

    op.drop_index("ix_llm_usage_created_at", table_name="llm_usage")
    op.drop_index("ix_llm_usage_organization_id", table_name="llm_usage")
    op.drop_table("llm_usage")
    op.drop_index("ix_reviews_revision_id", table_name="reviews")
    op.drop_index("ix_reviews_organization_id", table_name="reviews")
    op.drop_table("reviews")
