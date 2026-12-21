"""standard rules

Revision ID: 0008
Revises: 0007
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_OLD_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision',"
    "'post_review')"
)
_NEW_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision',"
    "'post_review','suggest_standards')"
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
        "standard_rules",
        *_common(),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id"),
            nullable=True,
        ),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("ecosystem", sa.String(16), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("guidance", sa.Text(), nullable=True),
        sa.Column("semgrep_yaml", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("status", sa.String(16), server_default="active", nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("pack", sa.String(64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind in ('executable','guidance')", name="ck_standard_rules_kind"),
        sa.CheckConstraint(
            "ecosystem in ('python','js_ts','php','dart')", name="ck_standard_rules_ecosystem"
        ),
        sa.CheckConstraint(
            "severity in ('critical','high','medium','low','info')",
            name="ck_standard_rules_severity",
        ),
        sa.CheckConstraint(
            "status in ('active','suggested','rejected')", name="ck_standard_rules_status"
        ),
        sa.CheckConstraint(
            "origin in ('starter','custom','suggested')", name="ck_standard_rules_origin"
        ),
        sa.CheckConstraint(
            "(kind = 'executable' AND semgrep_yaml IS NOT NULL) "
            "OR (kind = 'guidance' AND guidance IS NOT NULL)",
            name="ck_standard_rules_kind_fields",
        ),
    )
    op.create_index("ix_standard_rules_organization_id", "standard_rules", ["organization_id"])
    op.create_index("ix_standard_rules_project_id", "standard_rules", ["project_id"])
    op.create_index(
        "uq_standard_rules_org_key",
        "standard_rules",
        ["organization_id", "key"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        "uq_standard_rules_project_key",
        "standard_rules",
        ["project_id", "key"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold suggest_standards jobs.
    op.execute("DELETE FROM jobs WHERE kind = 'suggest_standards'")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.drop_index("uq_standard_rules_project_key", table_name="standard_rules")
    op.drop_index("uq_standard_rules_org_key", table_name="standard_rules")
    op.drop_index("ix_standard_rules_project_id", table_name="standard_rules")
    op.drop_index("ix_standard_rules_organization_id", table_name="standard_rules")
    op.drop_table("standard_rules")
