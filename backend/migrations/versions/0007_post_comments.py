"""review drafts and posted comments

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_OLD_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision')"
)
_NEW_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision',"
    "'post_review')"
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
        "review_drafts",
        *_common(),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_request_revisions.id"),
            nullable=False,
        ),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seeded_hash", sa.String(64), nullable=True),
        sa.UniqueConstraint("revision_id", name="uq_review_drafts_revision_id"),
    )
    op.create_index("ix_review_drafts_organization_id", "review_drafts", ["organization_id"])
    op.create_index("ix_review_drafts_revision_id", "review_drafts", ["revision_id"])

    op.create_table(
        "posted_comments",
        *_common(),
        sa.Column(
            "pull_request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_requests.id"),
            nullable=False,
        ),
        sa.Column(
            "revision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pull_request_revisions.id"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("dedupe_key", sa.String(128), nullable=False),
        sa.Column("github_comment_id", sa.BigInteger(), nullable=True),
        sa.Column("path", sa.String(1024), nullable=True),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("body_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.String(64), nullable=True),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "pull_request_id", "kind", "dedupe_key", name="uq_posted_comments_pr_kind_key"
        ),
        sa.CheckConstraint("kind in ('summary','inline')", name="ck_posted_comments_kind"),
        sa.CheckConstraint(
            "status in ('posted','failed','skipped')", name="ck_posted_comments_status"
        ),
    )
    op.create_index("ix_posted_comments_organization_id", "posted_comments", ["organization_id"])
    op.create_index("ix_posted_comments_pull_request_id", "posted_comments", ["pull_request_id"])
    op.create_index("ix_posted_comments_revision_id", "posted_comments", ["revision_id"])

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold post_review jobs.
    op.execute("DELETE FROM jobs WHERE kind = 'post_review'")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.drop_index("ix_posted_comments_revision_id", table_name="posted_comments")
    op.drop_index("ix_posted_comments_pull_request_id", table_name="posted_comments")
    op.drop_index("ix_posted_comments_organization_id", table_name="posted_comments")
    op.drop_table("posted_comments")
    op.drop_index("ix_review_drafts_revision_id", table_name="review_drafts")
    op.drop_index("ix_review_drafts_organization_id", table_name="review_drafts")
    op.drop_table("review_drafts")
