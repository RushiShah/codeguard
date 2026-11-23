"""unique organization name

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_organizations_name", "organizations", ["name"])


def downgrade() -> None:
    op.drop_constraint("uq_organizations_name", "organizations", type_="unique")
