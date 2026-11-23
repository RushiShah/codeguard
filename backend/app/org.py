from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Organization

DEFAULT_ORG_NAME = "default"


def get_or_create_default_org(session: Session) -> Organization:
    """Single-tenant for now: return the one default organization, creating it if missing."""
    org = session.scalars(
        select(Organization)
        .where(Organization.name == DEFAULT_ORG_NAME)
        .order_by(Organization.created_at, Organization.id)
        .limit(1)
    ).first()
    if org is None:
        org = Organization(name=DEFAULT_ORG_NAME)
        session.add(org)
        session.flush()
    return org
