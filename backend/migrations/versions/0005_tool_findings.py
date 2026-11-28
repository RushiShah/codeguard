"""tool runs and findings

Revision ID: 0005
Revises: 0004
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_OLD_KINDS = "kind in ('poll_project','ingest_revision','analyze_revision')"
_NEW_KINDS = "kind in ('poll_project','ingest_revision','analyze_revision','run_tools')"


def _common():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _revision_fk():
    return sa.Column(
        "revision_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("pull_request_revisions.id"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "tool_runs",
        *_common(),
        _revision_fk(),
        sa.Column("tool", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("findings_total", sa.Integer(), nullable=False),
        sa.Column("findings_stored", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(255), nullable=True),
        sa.UniqueConstraint("revision_id", "tool", name="uq_tool_runs_revision_id_tool"),
        sa.CheckConstraint(
            "status in ('ok','unavailable','timeout','failed','output_too_large')",
            name="ck_tool_runs_status",
        ),
    )
    op.create_index("ix_tool_runs_organization_id", "tool_runs", ["organization_id"])
    op.create_index("ix_tool_runs_revision_id", "tool_runs", ["revision_id"])

    op.create_table(
        "findings",
        *_common(),
        _revision_fk(),
        sa.Column("tool", sa.String(32), nullable=False),
        sa.Column("rule_id", sa.String(255), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column(
            "source", sa.String(16), nullable=False, server_default="tool_confirmed"
        ),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("snippet", sa.Text(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("suggested_fix", sa.Text(), nullable=True),
        sa.Column("in_diff", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint("revision_id", "fingerprint", name="uq_findings_revision_id_fingerprint"),
        sa.CheckConstraint(
            "severity in ('critical','high','medium','low','info')", name="ck_findings_severity"
        ),
        sa.CheckConstraint("confidence in ('high','medium','low')", name="ck_findings_confidence"),
        sa.CheckConstraint("source in ('tool_confirmed','ai_suspected')", name="ck_findings_source"),
    )
    op.create_index("ix_findings_organization_id", "findings", ["organization_id"])
    op.create_index("ix_findings_revision_id", "findings", ["revision_id"])
    op.create_index("ix_findings_revision_id_in_diff", "findings", ["revision_id", "in_diff"])

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold run_tools jobs; they are meaningless without the
    # tool tables anyway.
    op.execute("DELETE FROM jobs WHERE kind = 'run_tools'")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.drop_index("ix_findings_revision_id_in_diff", table_name="findings")
    op.drop_index("ix_findings_revision_id", table_name="findings")
    op.drop_index("ix_findings_organization_id", table_name="findings")
    op.drop_table("findings")
    op.drop_index("ix_tool_runs_revision_id", table_name="tool_runs")
    op.drop_index("ix_tool_runs_organization_id", table_name="tool_runs")
    op.drop_table("tool_runs")
