import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app.models import Finding, Job, LlmUsage, Organization, Review
from tests.test_models_tools import _finding, _rejects, _rev


def _review(session, org, rev, **kw):
    fields = dict(recommendation="review_carefully", ai_status="done")
    fields.update(kw)
    r = Review(organization_id=org.id, revision_id=rev.id, **fields)
    session.add(r)
    session.flush()
    return r


def _usage(session, org, rev=None, **kw):
    fields = dict(provider="anthropic", model="m", input_tokens=1, output_tokens=2, status="ok")
    fields.update(kw)
    u = LlmUsage(
        organization_id=org.id, revision_id=rev.id if rev is not None else None, **fields
    )
    session.add(u)
    session.flush()
    return u


def test_review_unique_per_revision(session):
    org, rev = _rev(session)
    _review(session, org, rev)
    _rejects(session, lambda: _review(session, org, rev))


def test_review_recommendation_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _review(session, org, rev, recommendation="bogus"))


@pytest.mark.parametrize(
    "rec", ["request_changes", "review_carefully", "no_blocking_issues_found"]
)
def test_review_recommendations_accepted(session, rec):
    org, rev = _rev(session)
    _review(session, org, rev, recommendation=rec)


def test_review_ai_status_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _review(session, org, rev, ai_status="bogus"))


@pytest.mark.parametrize(
    "st", ["done", "skipped_privacy", "unavailable", "failed", "budget_exceeded", "disabled"]
)
def test_review_ai_statuses_accepted(session, st):
    org, rev = _rev(session)
    _review(session, org, rev, ai_status=st)


def test_review_defaults(session):
    org, rev = _rev(session)
    r = _review(session, org, rev)
    rid = r.id
    session.expire_all()
    got = session.get(Review, rid)
    assert got.input_tokens == 0 and got.output_tokens == 0
    assert got.inputs_incomplete is False
    assert got.stats == {} and got.recommendation_reasons == []
    assert got.risk_level is None and got.ai_error is None and got.ai_model is None
    assert got.ai_summary is None and got.ai_change_request is None
    assert got.created_at is not None


def test_review_round_trip(session):
    org, rev = _rev(session)
    r = _review(
        session, org, rev, recommendation_reasons=["a", "b"], risk_level="high",
        ai_status="failed", ai_error="timeout", ai_model="m1", ai_summary="s",
        ai_change_request="c", input_tokens=5, output_tokens=6, inputs_incomplete=True,
        stats={"k": 1},
    )
    rid = r.id
    session.expire_all()
    got = session.get(Review, rid)
    assert got.recommendation_reasons == ["a", "b"] and got.risk_level == "high"
    assert got.ai_error == "timeout" and got.ai_model == "m1" and got.ai_summary == "s"
    assert got.ai_change_request == "c" and got.input_tokens == 5 and got.output_tokens == 6
    assert got.inputs_incomplete is True and got.stats == {"k": 1}


def test_llm_usage_round_trip_and_nullable_revision(session):
    org, rev = _rev(session)
    _usage(session, org, rev)
    u = _usage(session, org, None, status="error")
    uid = u.id
    session.expire_all()
    got = session.get(LlmUsage, uid)
    assert got.revision_id is None and got.status == "error" and got.created_at is not None
    assert got.provider == "anthropic" and got.input_tokens == 1 and got.output_tokens == 2


def test_llm_usage_status_check(session):
    org, _ = _rev(session)
    _rejects(session, lambda: _usage(session, org, status="bogus"))


@pytest.mark.parametrize("status", ["ok", "error"])
def test_llm_usage_statuses_accepted(session, status):
    org, _ = _rev(session)
    _usage(session, org, status=status)


def test_llm_usage_created_at_index(session):
    names = {i["name"] for i in sa.inspect(session.connection()).get_indexes("llm_usage")}
    assert "ix_llm_usage_created_at" in names


@pytest.mark.parametrize("triage", [None, "confirmed", "likely_false_positive", "unsure"])
def test_finding_triage_accepted(session, triage):
    org, rev = _rev(session)
    _finding(session, org, rev, triage=triage)


def test_finding_triage_check(session):
    org, rev = _rev(session)
    _rejects(session, lambda: _finding(session, org, rev, triage="bogus"))


def test_ai_finding_round_trip(session):
    org, rev = _rev(session)
    f = _finding(
        session, org, rev, source="ai_suspected", tool="ai", triage="unsure", triage_note="hm"
    )
    fid = f.id
    session.expire_all()
    got = session.get(Finding, fid)
    assert got.source == "ai_suspected" and got.tool == "ai"
    assert got.triage == "unsure" and got.triage_note == "hm"


def test_finding_triage_defaults_null(session):
    org, rev = _rev(session)
    f = _finding(session, org, rev)
    assert f.triage is None and f.triage_note is None


def test_job_kind_allows_review_revision(session):
    org, _ = _rev(session)
    session.add(Job(organization_id=org.id, kind="review_revision", dedupe_key="k", payload={}))
    session.flush()
    _rejects(
        session,
        lambda: (session.add(Job(organization_id=org.id, kind="bogus", dedupe_key="z")),
                 session.flush()),
    )
