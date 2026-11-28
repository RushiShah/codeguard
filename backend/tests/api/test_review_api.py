import secrets
import uuid
from datetime import datetime

import pytest
import sqlalchemy as sa

from app.auth import create_token
from app.config import get_settings
from app.models import Finding, Organization, Review

from .test_findings_api import mk_finding, mk_rev

REVIEW_FIELDS = {
    "revision_id", "recommendation", "recommendation_reasons", "risk_level", "ai_status",
    "ai_error", "ai_model", "ai_summary", "ai_change_request", "inputs_incomplete",
    "input_tokens", "output_tokens", "stats", "created_at", "counts",
}
SEVERITIES = ("critical", "high", "medium", "low", "info")
ZERO = {s: 0 for s in SEVERITIES}


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


def mk_review(session, rev, **kw):
    fields = dict(
        organization_id=rev.organization_id, revision_id=rev.id,
        recommendation="request_changes",
        recommendation_reasons=["semgrep: 1 high in changed lines", "regression risk: low"],
        risk_level="low", ai_status="done", ai_error=None, ai_model="claude-test",
        ai_summary="<script>alert(1)</script> summary", ai_change_request="Please fix.",
        inputs_incomplete=False, input_tokens=1200, output_tokens=300,
        stats={"files_included": 1},
    )
    fields.update(kw)
    r = Review(**fields)
    session.add(r)
    session.flush()
    return r


def mk_ai(session, rev, severity="high", line=7, triage=None):
    f = mk_finding(session, rev, tool="ai", severity=severity, line=line, rule="ai:review")
    f.source = "ai_suspected"
    f.triage = triage
    session.flush()
    return f


def test_review_shape_and_counts(api, session):
    rev = mk_rev(session)
    mk_finding(session, rev, severity="high")
    mk_finding(session, rev, severity="high", line=2, tool="gitleaks")
    mk_finding(session, rev, severity="low", line=3, tool="ruff")
    mk_finding(session, rev, severity="critical", line=4, in_diff=False)  # not in diff
    mk_ai(session, rev, severity="medium")
    mk_ai(session, rev, severity="medium", line=8)
    mk_ai(session, rev, severity="critical", line=9)
    other = mk_rev(session)
    mk_finding(session, other, severity="info")  # another revision
    mk_review(session, rev)

    r = api.get(f"/revisions/{rev.id}/review")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == REVIEW_FIELDS
    assert body["revision_id"] == str(rev.id)
    assert body["recommendation"] == "request_changes"
    assert body["recommendation_reasons"] == [
        "semgrep: 1 high in changed lines", "regression risk: low",
    ]
    assert body["risk_level"] == "low"
    assert (body["ai_status"], body["ai_error"], body["ai_model"]) == ("done", None, "claude-test")
    # Stored verbatim: the API returns JSON; escaping is the display layer's job.
    assert body["ai_summary"] == "<script>alert(1)</script> summary"
    assert body["ai_change_request"] == "Please fix."
    assert body["inputs_incomplete"] is False
    assert (body["input_tokens"], body["output_tokens"]) == (1200, 300)
    assert body["stats"] == {"files_included": 1}
    datetime.fromisoformat(body["created_at"])
    assert body["counts"] == {
        "tool_in_diff": {**ZERO, "high": 2, "low": 1},
        "ai_suspected": {**ZERO, "critical": 1, "medium": 2},
    }
    for hidden in ("organization_id", "fingerprint"):
        assert hidden not in r.text


def test_review_counts_are_zero_without_findings(api, session):
    rev = mk_rev(session)
    mk_review(session, rev, recommendation="review_carefully", ai_status="failed",
              ai_error="rate_limited", ai_summary=None, ai_change_request=None,
              inputs_incomplete=True, risk_level=None)
    body = api.get(f"/revisions/{rev.id}/review").json()
    assert body["counts"] == {"tool_in_diff": ZERO, "ai_suspected": ZERO}
    assert (body["ai_status"], body["ai_error"]) == ("failed", "rate_limited")
    assert body["ai_summary"] is None and body["ai_change_request"] is None
    assert body["risk_level"] is None and body["inputs_incomplete"] is True


def test_review_counts_use_one_grouped_query(api, session, engine):
    rev = mk_rev(session)
    mk_finding(session, rev, severity="high")
    mk_ai(session, rev)
    mk_review(session, rev)
    statements = []

    def spy(conn, cursor, statement, *a):
        if "findings" in statement.lower():
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", spy)
    try:
        assert api.get(f"/revisions/{rev.id}/review").status_code == 200
    finally:
        sa.event.remove(engine, "before_cursor_execute", spy)
    assert len(statements) == 1 and "GROUP BY" in statements[0].upper()


def test_no_review_yet_404(api, session):
    rev = mk_rev(session)
    r = api.get(f"/revisions/{rev.id}/review")
    assert r.status_code == 404 and r.json() == {"detail": "no review yet"}


def test_unknown_revision_404(api):
    r = api.get(f"/revisions/{uuid.uuid4()}/review")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


def test_other_org_revision_404(api, session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    rev = mk_rev(session, org)
    mk_review(session, rev)
    r = api.get(f"/revisions/{rev.id}/review")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


def test_review_requires_login(client, session):
    rev = mk_rev(session)
    mk_review(session, rev)
    assert client.get(f"/revisions/{rev.id}/review").status_code == 401


def test_review_malformed_id_422(api):
    assert api.get("/revisions/not-a-uuid/review").status_code == 422


# ---- findings: source filter and triage ----

def test_findings_source_filter(api, session):
    rev = mk_rev(session)
    tool = mk_finding(session, rev, severity="high")
    ai = mk_ai(session, rev, severity="medium")
    body = api.get(f"/revisions/{rev.id}/findings").json()
    assert {i["id"] for i in body["items"]} == {str(tool.id), str(ai.id)}
    body = api.get(f"/revisions/{rev.id}/findings?source=ai_suspected").json()
    assert [i["id"] for i in body["items"]] == [str(ai.id)] and body["total"] == 1
    assert body["items"][0]["source"] == "ai_suspected" and body["items"][0]["tool"] == "ai"
    body = api.get(f"/revisions/{rev.id}/findings?source=tool_confirmed").json()
    assert [i["id"] for i in body["items"]] == [str(tool.id)] and body["total"] == 1
    body = api.get(
        f"/revisions/{rev.id}/findings?source=ai_suspected&severity=high"
    ).json()
    assert body == {"items": [], "total": 0}


def test_findings_show_triage(api, session):
    rev = mk_rev(session)
    f = mk_finding(session, rev, severity="high")
    f.triage = "likely_false_positive"
    f.triage_note = "test fixture only"
    plain = mk_finding(session, rev, severity="low", line=3)
    session.flush()
    r = api.get(f"/revisions/{rev.id}/findings")
    items = {i["id"]: i for i in r.json()["items"]}
    assert (items[str(f.id)]["triage"], items[str(f.id)]["triage_note"]) == (
        "likely_false_positive", "test fixture only",
    )
    assert items[str(plain.id)]["triage"] is None
    assert items[str(plain.id)]["triage_note"] is None
    for hidden in ("organization_id", "fingerprint", "revision_id"):
        assert hidden not in r.text


def test_findings_triage_is_not_a_filter(api, session):
    """AI triage never hides a finding: a likely false positive is still listed."""
    rev = mk_rev(session)
    f = mk_finding(session, rev, severity="critical")
    f.triage = "likely_false_positive"
    session.flush()
    body = api.get(f"/revisions/{rev.id}/findings").json()
    assert [i["id"] for i in body["items"]] == [str(f.id)]
    assert session.scalar(sa.select(sa.func.count()).select_from(Finding)) == 1
