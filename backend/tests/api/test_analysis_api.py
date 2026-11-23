import secrets
import uuid

import pytest

from app.auth import create_token
from app.config import get_settings
from app.models import (
    Organization, Project, PullRequest, PullRequestRevision, RevisionAnalysis,
)
from app.org import get_or_create_default_org

ANALYSIS_FIELDS = {
    "revision_id", "status", "risk_level", "risk_reasons", "changed_symbols", "impacts",
    "stats", "created_at",
}
SHA = "a" * 40


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


def mk_rev(session, org=None):
    org = org or get_or_create_default_org(session)
    p = Project(organization_id=org.id, name="demo", source_type="github", github_repo="o/r")
    session.add(p)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=p.id, number=1, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="o/r",
        html_url="https://github.com/o/r/pull/1", latest_head_sha=SHA,
    )
    session.add(pr)
    session.flush()
    rev = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha=SHA, base_sha="b" * 40,
        status="ready",
    )
    session.add(rev)
    session.flush()
    return rev


def mk_analysis(session, rev):
    a = RevisionAnalysis(
        organization_id=rev.organization_id, revision_id=rev.id, status="ready", error=None,
        risk_level="high",
        risk_reasons=["removed public symbol helper (lib.py) has 1 caller"],
        changed_symbols=[{"path": "lib.py", "qualname": "helper", "change": "removed"}],
        impacts=[{"caller_count": 1}],
        stats={"files_indexed": 2},
    )
    session.add(a)
    session.flush()
    return a


def test_analysis_200(api, session):
    rev = mk_rev(session)
    mk_analysis(session, rev)
    r = api.get(f"/revisions/{rev.id}/analysis")
    assert r.status_code == 200
    j = r.json()
    assert set(j) == ANALYSIS_FIELDS
    assert j["revision_id"] == str(rev.id) and j["status"] == "ready"
    assert j["risk_level"] == "high"
    assert j["risk_reasons"] == ["removed public symbol helper (lib.py) has 1 caller"]
    assert j["changed_symbols"][0]["qualname"] == "helper"
    assert j["impacts"] == [{"caller_count": 1}] and j["stats"] == {"files_indexed": 2}
    assert "organization_id" not in r.text and "error" not in j


def test_analysis_missing_row_404(api, session):
    rev = mk_rev(session)
    r = api.get(f"/revisions/{rev.id}/analysis")
    assert r.status_code == 404 and r.json() == {"detail": "no analysis yet"}


def test_analysis_unknown_revision_404(api):
    r = api.get(f"/revisions/{uuid.uuid4()}/analysis")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


def test_analysis_other_org_revision_404(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    rev = mk_rev(session, org)
    mk_analysis(session, rev)
    r = api.get(f"/revisions/{rev.id}/analysis")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


def test_analysis_requires_login(client, session):
    rev = mk_rev(session)
    mk_analysis(session, rev)
    assert client.get(f"/revisions/{rev.id}/analysis").status_code == 401


def test_analysis_malformed_id_422(api):
    assert api.get("/revisions/not-a-uuid/analysis").status_code == 422
