from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.models import Job, Organization, Project, StandardRule
from tests.test_models_tools import _rejects


def _org_project(session, name="Acme", project_name="p"):
    org = Organization(name=name)
    session.add(org)
    session.flush()
    p = Project(organization_id=org.id, name=project_name, source_type="github", github_repo="a/b")
    session.add(p)
    session.flush()
    return org, p


def _rule(session, org, project=None, **kw):
    fields = dict(
        key="no-eval", title="No eval", kind="guidance", ecosystem="python",
        severity="high", origin="custom", guidance="Do not use eval.",
    )
    fields.update(kw)
    r = StandardRule(
        organization_id=org.id, project_id=project.id if project is not None else None, **fields
    )
    session.add(r)
    session.flush()
    return r


def test_org_level_key_unique(session):
    org, _ = _org_project(session)
    _rule(session, org)
    _rejects(session, lambda: _rule(session, org))
    _rule(session, org, key="other")


def test_project_level_key_unique_per_project(session):
    org, p1 = _org_project(session)
    p2 = Project(organization_id=org.id, name="p2", source_type="github", github_repo="a/c")
    session.add(p2)
    session.flush()
    _rule(session, org, p1)
    _rejects(session, lambda: _rule(session, org, p1))
    _rule(session, org, p2)  # same key, different project


def test_same_key_org_and_project_allowed(session):
    org, p = _org_project(session)
    _rule(session, org)
    _rule(session, org, p)


def test_same_key_other_org_allowed(session):
    org, _ = _org_project(session)
    org2, _ = _org_project(session, name="Beta")
    _rule(session, org)
    _rule(session, org2)


def test_partial_indexes_declared():
    names = {i.name: i for i in StandardRule.__table__.indexes}
    assert names["uq_standard_rules_org_key"].unique
    assert names["uq_standard_rules_project_key"].unique


@pytest.mark.parametrize("field,good,bad", [
    ("kind", ["executable", "guidance"], "bogus"),
    ("ecosystem", ["python", "js_ts", "php", "dart"], "go"),
    ("severity", ["critical", "high", "medium", "low", "info"], "bogus"),
    ("status", ["active", "suggested", "rejected"], "bogus"),
    ("origin", ["starter", "custom", "suggested"], "bogus"),
])
def test_checks(session, field, good, bad):
    org, _ = _org_project(session)
    for i, v in enumerate(good):
        kw = {field: v, "key": f"k{i}", "semgrep_yaml": "rules: []", "guidance": "g"}
        _rule(session, org, **kw)
    _rejects(session, lambda: _rule(session, org, key="bad", **{field: bad}))


def test_kind_fields_check(session):
    org, _ = _org_project(session)
    _rejects(session, lambda: _rule(
        session, org, key="a", kind="executable", guidance="g", semgrep_yaml=None))
    _rejects(session, lambda: _rule(
        session, org, key="b", kind="guidance", guidance=None, semgrep_yaml="rules: []"))
    _rule(session, org, key="c", kind="executable", guidance=None, semgrep_yaml="rules: []")
    _rule(session, org, key="d", kind="guidance", guidance="g", semgrep_yaml=None)
    _rule(session, org, key="e", kind="executable", guidance="g", semgrep_yaml="rules: []")
    _rule(session, org, key="f", kind="guidance", guidance="g", semgrep_yaml="rules: []")


def test_defaults_and_nullables(session):
    org, _ = _org_project(session)
    r = _rule(session, org)
    assert r.enabled is True and r.status == "active"
    assert r.project_id is None and r.pack is None and r.semgrep_yaml is None
    assert r.updated_at.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - r.updated_at).total_seconds()) < 60


def test_project_fk(session):
    import uuid
    org, _ = _org_project(session)
    bogus = type("P", (), {"id": uuid.uuid4()})()
    _rejects(session, lambda: _rule(session, org, bogus))


def test_round_trip(session):
    org, p = _org_project(session)
    r = _rule(
        session, org, p, key="k1", title="T" * 120, kind="executable", ecosystem="js_ts",
        severity="critical", guidance="why", semgrep_yaml="rules:\n- id: x\n", enabled=False,
        status="suggested", origin="starter", pack="owasp-js",
    )
    session.expire_all()
    got = session.get(StandardRule, r.id)
    assert (got.key, got.title, got.kind, got.ecosystem, got.severity) == (
        "k1", "T" * 120, "executable", "js_ts", "critical")
    assert got.guidance == "why" and got.semgrep_yaml == "rules:\n- id: x\n"
    assert got.enabled is False and got.status == "suggested" and got.origin == "starter"
    assert got.pack == "owasp-js" and got.project_id == p.id and got.organization_id == org.id


def test_job_kind_suggest_standards(session):
    org, _ = _org_project(session)
    session.add(Job(organization_id=org.id, kind="suggest_standards", dedupe_key="s1"))
    session.flush()
    _rejects(session, lambda: (
        session.add(Job(organization_id=org.id, kind="bogus", dedupe_key="s2")), session.flush()))
