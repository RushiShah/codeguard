import secrets
import uuid

import pytest

from app.auth import create_token
from app.config import get_settings
from app.models import (
    Finding, Organization, Project, PullRequest, PullRequestRevision, ToolRun,
)
from app.org import get_or_create_default_org

FINDING_FIELDS = {
    "id", "tool", "rule_id", "severity", "confidence", "source", "title", "description",
    "path", "start_line", "end_line", "snippet", "why", "suggested_fix", "in_diff",
    "triage", "triage_note",
}
TOOL_RUN_FIELDS = {"tool", "status", "duration_ms", "findings_total", "findings_stored", "error"}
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


_n = [0]


def mk_finding(session, rev, *, tool="semgrep", severity="medium", path="a.py", line=1,
               in_diff=True, rule="r"):
    _n[0] += 1
    f = Finding(
        organization_id=rev.organization_id, revision_id=rev.id, tool=tool, rule_id=rule,
        severity=severity, confidence="high", source="tool_confirmed", title=f"t{_n[0]}",
        description="d", path=path, start_line=line, end_line=line, snippet="s", why="w",
        suggested_fix=None, in_diff=in_diff, fingerprint=f"{_n[0]:064d}",
    )
    session.add(f)
    session.flush()
    return f


def mk_tool_run(session, rev, tool, status="ok", error=None, total=0, stored=0):
    session.add(ToolRun(
        organization_id=rev.organization_id, revision_id=rev.id, tool=tool, status=status,
        version=None, duration_ms=42, findings_total=total, findings_stored=stored, error=error,
    ))
    session.flush()


def seed(session):
    rev = mk_rev(session)
    rows = {
        "legacy_crit": mk_finding(session, rev, severity="critical", path="z.py", in_diff=False),
        "diff_low": mk_finding(session, rev, severity="low", path="a.py", line=9),
        "diff_crit_b": mk_finding(session, rev, severity="critical", path="b.py", line=3),
        "diff_crit_a5": mk_finding(session, rev, severity="critical", path="a.py", line=5),
        "diff_crit_a2": mk_finding(session, rev, severity="critical", path="a.py", line=2,
                                   tool="gitleaks"),
        "diff_info": mk_finding(session, rev, severity="info", path="a.py", line=1, tool="ruff"),
        "legacy_high": mk_finding(session, rev, severity="high", path="a.py", in_diff=False,
                                  tool="ruff"),
    }
    return rev, rows


def ids(body):
    return [item["id"] for item in body["items"]]


def test_findings_default_shows_only_in_diff_in_order(api, session):
    rev, rows = seed(session)
    r = api.get(f"/revisions/{rev.id}/findings")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"items", "total"}
    assert body["total"] == 5
    assert ids(body) == [str(rows[k].id) for k in (
        "diff_crit_a2", "diff_crit_a5", "diff_crit_b", "diff_low", "diff_info",
    )]
    item = body["items"][0]
    assert set(item) == FINDING_FIELDS
    assert item["tool"] == "gitleaks" and item["severity"] == "critical"
    assert item["in_diff"] is True and item["source"] == "tool_confirmed"
    assert (item["path"], item["start_line"], item["end_line"]) == ("a.py", 2, 2)
    for hidden in ("organization_id", "fingerprint", "revision_id"):
        assert hidden not in r.text


def test_findings_in_diff_all_and_false(api, session):
    rev, rows = seed(session)
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=all").json()
    assert body["total"] == 7
    assert ids(body) == [str(rows[k].id) for k in (
        "diff_crit_a2", "diff_crit_a5", "diff_crit_b", "diff_low", "diff_info",
        "legacy_crit", "legacy_high",
    )]
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=false").json()
    assert body["total"] == 2
    assert ids(body) == [str(rows["legacy_crit"].id), str(rows["legacy_high"].id)]
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=true").json()
    assert body["total"] == 5


def test_findings_severity_and_tool_filters(api, session):
    rev, rows = seed(session)
    body = api.get(f"/revisions/{rev.id}/findings?severity=critical").json()
    assert body["total"] == 3
    body = api.get(f"/revisions/{rev.id}/findings?severity=critical&in_diff=all").json()
    assert body["total"] == 4
    body = api.get(f"/revisions/{rev.id}/findings?tool=ruff&in_diff=all").json()
    assert ids(body) == [str(rows["diff_info"].id), str(rows["legacy_high"].id)]
    body = api.get(f"/revisions/{rev.id}/findings?tool=ruff&severity=high&in_diff=all").json()
    assert ids(body) == [str(rows["legacy_high"].id)] and body["total"] == 1
    body = api.get(f"/revisions/{rev.id}/findings?tool=gitleaks&severity=info").json()
    assert body == {"items": [], "total": 0}


@pytest.mark.parametrize("query", [
    "severity=bogus", "tool=eslint", "in_diff=yes", "in_diff=", "limit=0", "limit=501",
    "limit=-1", "offset=-1", "limit=abc", "source=bogus", "source=", "source=AI_SUSPECTED",
])
def test_findings_invalid_params_422(api, session, query):
    rev, _ = seed(session)
    assert api.get(f"/revisions/{rev.id}/findings?{query}").status_code == 422


def test_findings_pagination(api, session):
    rev, rows = seed(session)
    order = ["diff_crit_a2", "diff_crit_a5", "diff_crit_b", "diff_low", "diff_info",
             "legacy_crit", "legacy_high"]
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=all&limit=2&offset=0").json()
    assert ids(body) == [str(rows[k].id) for k in order[:2]] and body["total"] == 7
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=all&limit=2&offset=2").json()
    assert ids(body) == [str(rows[k].id) for k in order[2:4]]
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=all&limit=500&offset=6").json()
    assert ids(body) == [str(rows["legacy_high"].id)] and body["total"] == 7
    body = api.get(f"/revisions/{rev.id}/findings?in_diff=all&offset=99").json()
    assert body == {"items": [], "total": 7}
    assert api.get(f"/revisions/{rev.id}/findings?limit=1").status_code == 200
    assert api.get(f"/revisions/{rev.id}/findings?limit=500").status_code == 200


def test_findings_ties_ordered_by_id(api, session):
    rev = mk_rev(session)
    made = [mk_finding(session, rev, rule=f"r{i}") for i in range(4)]
    body = api.get(f"/revisions/{rev.id}/findings").json()
    assert ids(body) == sorted(str(f.id) for f in made)


def test_findings_only_for_that_revision(api, session):
    rev, _ = seed(session)
    other = mk_rev(session)
    mk_finding(session, other)
    assert api.get(f"/revisions/{other.id}/findings").json()["total"] == 1
    assert api.get(f"/revisions/{rev.id}/findings?in_diff=all").json()["total"] == 7


def test_empty_revision_gives_empty_lists(api, session):
    rev = mk_rev(session)
    assert api.get(f"/revisions/{rev.id}/findings").json() == {"items": [], "total": 0}
    assert api.get(f"/revisions/{rev.id}/findings?in_diff=all").json() == {
        "items": [], "total": 0,
    }
    r = api.get(f"/revisions/{rev.id}/tool-runs")
    assert r.status_code == 200 and r.json() == []


@pytest.mark.parametrize("route", ["findings", "tool-runs"])
def test_unknown_revision_404(api, route):
    r = api.get(f"/revisions/{uuid.uuid4()}/{route}")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


@pytest.mark.parametrize("route", ["findings", "tool-runs"])
def test_other_org_revision_404(api, session, route):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    rev = mk_rev(session, org)
    mk_finding(session, rev)
    mk_tool_run(session, rev, "semgrep")
    r = api.get(f"/revisions/{rev.id}/{route}")
    assert r.status_code == 404 and r.json() == {"detail": "revision not found"}


@pytest.mark.parametrize("route", ["findings", "tool-runs"])
def test_requires_login(client, session, route):
    rev, _ = seed(session)
    assert client.get(f"/revisions/{rev.id}/{route}").status_code == 401


@pytest.mark.parametrize("route", ["findings", "tool-runs"])
def test_malformed_id_422(api, route):
    assert api.get(f"/revisions/not-a-uuid/{route}").status_code == 422


def test_tool_runs_listed_by_tool(api, session):
    rev = mk_rev(session)
    mk_tool_run(session, rev, "semgrep", total=3, stored=3)
    unavailable = "docker or the tool image is not available: run docker pull x/ruff:1"
    mk_tool_run(session, rev, "ruff", status="unavailable", error=unavailable)
    mk_tool_run(session, rev, "gitleaks", status="timeout", error="tool timed out")
    other = mk_rev(session)
    mk_tool_run(session, other, "semgrep")
    r = api.get(f"/revisions/{rev.id}/tool-runs")
    assert r.status_code == 200
    body = r.json()
    assert [t["tool"] for t in body] == ["gitleaks", "ruff", "semgrep"]
    assert all(set(t) == TOOL_RUN_FIELDS for t in body)
    assert body[0] == {
        "tool": "gitleaks", "status": "timeout", "duration_ms": 42, "findings_total": 0,
        "findings_stored": 0, "error": "tool timed out",
    }
    assert body[1]["error"] == unavailable
    assert body[2] == {
        "tool": "semgrep", "status": "ok", "duration_ms": 42, "findings_total": 3,
        "findings_stored": 3, "error": None,
    }
    assert "organization_id" not in r.text and "revision_id" not in r.text
