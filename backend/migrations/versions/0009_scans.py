"""whole-codebase scans

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_OLD_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision',"
    "'post_review','suggest_standards')"
)
_NEW_KINDS = (
    "kind in ('poll_project','ingest_revision','analyze_revision','run_tools','review_revision',"
    "'post_review','suggest_standards','scan_tools','scan_report')"
)


def _common():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _fk(table: str, nullable: bool = False):
    return sa.Column(
        f"{table[:-1]}_id", postgresql.UUID(as_uuid=True), sa.ForeignKey(f"{table}.id"),
        nullable=nullable,
    )


def upgrade() -> None:
    op.create_table(
        "scans",
        *_common(),
        _fk("projects"),
        _fk("snapshots"),
        sa.Column("status", sa.String(16), server_default="queued", nullable=False),
        sa.Column("error", sa.String(255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ai_status", sa.String(24), server_default="pending", nullable=False),
        sa.Column("ai_error", sa.String(64), nullable=True),
        sa.Column("ai_model", sa.String(64), nullable=True),
        sa.Column("ai_summary", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("gaps", sa.JSON(), nullable=False),
        sa.Column("stats", sa.JSON(), nullable=False),
        sa.CheckConstraint("status in ('queued','running','ready','failed')", name="ck_scans_status"),
        sa.CheckConstraint(
            "ai_status in ('pending','done','skipped_privacy','disabled','budget_exceeded',"
            "'unavailable','failed')",
            name="ck_scans_ai_status",
        ),
    )
    op.create_index("ix_scans_organization_id", "scans", ["organization_id"])
    op.create_index("ix_scans_project_id_created_at", "scans", ["project_id", "created_at"])

    op.create_table(
        "scan_tool_runs",
        *_common(),
        sa.Column("scan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("scans.id"), nullable=False),
        sa.Column("tool", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("findings_total", sa.Integer(), nullable=False),
        sa.Column("findings_stored", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(255), nullable=True),
        sa.UniqueConstraint("scan_id", "tool", name="uq_scan_tool_runs_scan_id_tool"),
        sa.CheckConstraint(
            "status in ('ok','unavailable','timeout','failed','output_too_large')",
            name="ck_scan_tool_runs_status",
        ),
    )
    op.create_index("ix_scan_tool_runs_organization_id", "scan_tool_runs", ["organization_id"])
    op.create_index("ix_scan_tool_runs_scan_id", "scan_tool_runs", ["scan_id"])

    op.create_table(
        "scan_findings",
        *_common(),
        sa.Column("scan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("scans.id"), nullable=False),
        sa.Column("tool", sa.String(32), nullable=False),
        sa.Column("rule_id", sa.String(255), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), server_default="tool_confirmed", nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("snippet", sa.Text(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("suggested_fix", sa.Text(), nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("triage", sa.String(24), nullable=True),
        sa.Column("triage_note", sa.Text(), nullable=True),
        sa.Column("hotspot_rank", sa.Integer(), nullable=True),
        sa.UniqueConstraint("scan_id", "fingerprint", name="uq_scan_findings_scan_id_fingerprint"),
        sa.CheckConstraint(
            "severity in ('critical','high','medium','low','info')",
            name="ck_scan_findings_severity",
        ),
        sa.CheckConstraint(
            "confidence in ('high','medium','low')", name="ck_scan_findings_confidence"
        ),
        sa.CheckConstraint(
            "source in ('tool_confirmed','ai_suspected')", name="ck_scan_findings_source"
        ),
        sa.CheckConstraint(
            "triage in ('confirmed','likely_false_positive','unsure')",
            name="ck_scan_findings_triage",
        ),
    )
    op.create_index("ix_scan_findings_organization_id", "scan_findings", ["organization_id"])
    op.create_index("ix_scan_findings_scan_id_severity", "scan_findings", ["scan_id", "severity"])

    op.add_column(
        "llm_usage",
        sa.Column("scan_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("scans.id"), nullable=True),
    )

    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _NEW_KINDS)


def downgrade() -> None:
    # The old constraint cannot hold scan jobs.
    op.execute("DELETE FROM jobs WHERE kind IN ('scan_tools','scan_report')")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_kind", "jobs", _OLD_KINDS)

    op.drop_column("llm_usage", "scan_id")

    op.drop_index("ix_scan_findings_scan_id_severity", table_name="scan_findings")
    op.drop_index("ix_scan_findings_organization_id", table_name="scan_findings")
    op.drop_table("scan_findings")
    op.drop_index("ix_scan_tool_runs_scan_id", table_name="scan_tool_runs")
    op.drop_index("ix_scan_tool_runs_organization_id", table_name="scan_tool_runs")
    op.drop_table("scan_tool_runs")
    op.drop_index("ix_scans_project_id_created_at", table_name="scans")
    op.drop_index("ix_scans_organization_id", table_name="scans")
    op.drop_table("scans")
