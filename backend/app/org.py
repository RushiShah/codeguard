from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Organization

DEFAULT_ORG_NAME = "default"


def _find(session: Session) -> Organization | None:
    return session.scalars(
        select(Organization)
        .where(Organization.name == DEFAULT_ORG_NAME)
        .order_by(Organization.created_at, Organization.id)
        .limit(1)
    ).first()


def get_or_create_default_org(session: Session) -> Organization:
    """Single-tenant for now: return the one default organization, creating it if missing.

    organizations.name is unique; if a concurrent request inserts it first we roll back our
    savepoint and re-select the winner's row.
    """
    org = _find(session)
    if org is not None:
        return org
    try:
        with session.begin_nested():
            org = Organization(name=DEFAULT_ORG_NAME)
            session.add(org)
    except IntegrityError:
        org = _find(session)
        if org is None:
            raise
    return org
