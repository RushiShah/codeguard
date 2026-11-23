import secrets
import uuid

import pytest
from sqlalchemy import event, select

from app.auth import create_token
from app.config import get_settings
from app.models import (
    Job, Organization, Project, PullRequest, PullRequestFile, PullRequestRevision,
)
from app.org import get_or_create_default_org

PROJECT_FIELDS = {
    "id", "name", "source_type", "github_repo", "privacy_mode", "review_enabled", "created_at",
}
PULL_FIELDS = {
    "id", "number", "title", "author", "state", "draft", "base_ref", "head_ref", "head_repo",
    "html_url", "latest_head_sha", "latest_revision_status",
}
REVISION_FIELDS = {
    "id", "head_sha", "base_sha", "status", "error", "snapshot_id", "files_total",
    "patches_truncated", "created_at",
}
FILE_FIELDS = {
    "path", "previous_path", "status", "additions", "deletions", "patch_available",
    "changed_ranges",
}
GH_TOKEN = "ghp_" + "A1b2C3d4" * 4
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
PATCH = "@@ -1 +1 @@ -a +b"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(s, "github_token", GH_TOKEN)


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


def mk_project(session, source_type="github", **kw):
    org = get_or_create_default_org(session)
    if source_type == "github":
        kw.setdefault("github_repo", "octo/repo")
    p = Project(organization_id=org.id, name="demo", source_type=source_type, **kw)
    session.add(p)
    session.flush()
    return p


def mk_pull(session, project, number=1, head=SHA_A, **kw):
    pr = PullRequest(
        organization_id=project.organization_id, project_id=project.id, number=number,
        title=kw.pop("title", f"PR {number}"), author="alice", state="open", draft=False,
        base_ref="main", head_ref="feat", head_repo="octo/repo",
        html_url=f"https://github.com/octo/repo/pull/{number}", latest_head_sha=head, **kw,
    )
    session.add(pr)
    session.flush()
    return pr


def mk_rev(session, pr, head=SHA_A, status="ready", **kw):
    rev = PullRequestRevision(
        organization_id=pr.organization_id, pull_request_id=pr.id, head_sha=head,
        base_sha=SHA_C, status=status, files_total=kw.pop("files_total", 0), **kw,
    )
    session.add(rev)
    session.flush()
    return rev


def mk_file(session, rev, path, patch=PATCH, **kw):
    f = PullRequestFile(
        organization_id=rev.organization_id, revision_id=rev.id, path=path,
        status=kw.pop("status", "modified"), additions=1, deletions=1, patch=patch,
        patch_available=patch is not None, changed_ranges=[[1, 1]], **kw,
    )
    session.add(f)
    session.flush()
    return f


def other_org_pull(session):
    org = Organization(name="other")
    session.add(org)
    session.flush()
    p = Project(
        organization_id=org.id, name="x", source_type="github", github_repo="o/r",
        review_enabled=True,
    )
    session.add(p)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=p.id, number=1, title="t", author="a",
        state="open", draft=False, base_ref="m", head_ref="h", head_repo="o/r",
        html_url="https://github.com/o/r/pull/1", latest_head_sha=SHA_A,
    )
    session.add(pr)
    session.flush()
    rev = mk_rev(session, pr)
    mk_file(session, rev, "a.py")
    return p, pr, rev


# ---- auth / 404 ----

ROUTES = [
    ("patch", "/projects/{p}", {"review_enabled": True}),
    ("post", "/projects/{p}/poll", None),
    ("get", "/projects/{p}/pulls", None),
    ("get", "/pulls/{p}", None),
    ("get", "/revisions/{p}/files", None),
]


def _call(c, method, path, pid, body):
    return getattr(c, method)(path.format(p=pid), **({"json": body} if body is not None else {}))


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_auth_required(client, method, path, body):
    assert _call(client, method, path, uuid.uuid4(), body).status_code == 401


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_unknown_ids_404(api, method, path, body):
    assert _call(api, method, path, uuid.uuid4(), body).status_code == 404


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_other_org_ids_404(api, session, method, path, body):
    p, pr, rev = other_org_pull(session)
    pid = {
        "/projects/{p}": p.id, "/projects/{p}/poll": p.id, "/projects/{p}/pulls": p.id,
        "/pulls/{p}": pr.id, "/revisions/{p}/files": rev.id,
    }[path]
    assert _call(api, method, path, pid, body).status_code == 404
    assert session.scalars(select(Job)).first() is None
    session.expire_all()
    assert session.get(Project, p.id).review_enabled is True


# ---- PATCH project ----

def test_patch_enables_review(api, session):
    p = mk_project(session)
    r = api.patch(f"/projects/{p.id}", json={"review_enabled": True})
    assert r.status_code == 200
    assert set(r.json()) == PROJECT_FIELDS
    assert r.json()["review_enabled"] is True
    session.expire_all()
    assert session.get(Project, p.id).review_enabled is True
    r = api.patch(f"/projects/{p.id}", json={"review_enabled": False})
    assert r.json()["review_enabled"] is False


def test_patch_zip_project_409(api, session):
    p = mk_project(session, "zip")
    r = api.patch(f"/projects/{p.id}", json={"review_enabled": True})
    assert r.status_code == 409
    session.expire_all()
    assert session.get(Project, p.id).review_enabled is False


@pytest.mark.parametrize(
    "body", [{}, {"review_enabled": "maybe"}, {"review_enabled": True, "name": "x"}]
)
def test_patch_validation_422(api, session, body):
    p = mk_project(session)
    assert api.patch(f"/projects/{p.id}", json=body).status_code == 422


def test_project_get_exposes_review_enabled(api, session):
    p = mk_project(session)
    j = api.get(f"/projects/{p.id}").json()
    assert set(j) == PROJECT_FIELDS and j["review_enabled"] is False


# ---- POST poll ----

def test_poll_enqueues_once(api, session):
    p = mk_project(session, review_enabled=True)
    r = api.post(f"/projects/{p.id}/poll")
    assert r.status_code == 202 and r.json() == {"queued": True}
    r = api.post(f"/projects/{p.id}/poll")
    assert r.status_code == 202 and r.json() == {"queued": False}
    jobs = list(session.scalars(select(Job)))
    assert len(jobs) == 1
    assert jobs[0].kind == "poll_project" and jobs[0].dedupe_key == str(p.id)
    assert jobs[0].payload == {"project_id": str(p.id)}
    assert jobs[0].status == "queued"


@pytest.mark.parametrize("token", [None, ""])
def test_poll_no_token_503_without_enqueue(api, session, monkeypatch, token):
    monkeypatch.setattr(get_settings(), "github_token", token)
    p = mk_project(session, review_enabled=True)
    r = api.post(f"/projects/{p.id}/poll")
    assert r.status_code == 503 and r.json() == {"detail": "GitHub is not configured"}
    assert GH_TOKEN not in r.text
    assert session.scalars(select(Job)).first() is None


def test_poll_zip_project_409(api, session):
    p = mk_project(session, "zip")
    assert api.post(f"/projects/{p.id}/poll").status_code == 409
    assert session.scalars(select(Job)).first() is None


def test_poll_review_disabled_409(api, session):
    p = mk_project(session)
    assert api.post(f"/projects/{p.id}/poll").status_code == 409
    assert session.scalars(select(Job)).first() is None


# ---- GET pulls ----

def test_list_pulls_exact_fields_order_and_status(api, session):
    p = mk_project(session)
    pr1 = mk_pull(session, p, 1, SHA_A)
    pr2 = mk_pull(session, p, 2, SHA_B)
    pr3 = mk_pull(session, p, 3, SHA_C)
    mk_rev(session, pr1, SHA_A, "ready")
    mk_rev(session, pr2, SHA_A, "ready")  # stale revision only: latest sha has none
    mk_rev(session, pr3, SHA_C, "failed", error="boom")
    mk_rev(session, pr3, SHA_A, "ready")
    r = api.get(f"/projects/{p.id}/pulls")
    assert r.status_code == 200
    rows = r.json()
    assert [x["number"] for x in rows] == [3, 2, 1]
    for x in rows:
        assert set(x) == PULL_FIELDS
    assert [x["latest_revision_status"] for x in rows] == ["failed", None, "ready"]
    assert rows[0]["id"] == str(pr3.id) and rows[0]["title"] == "PR 3"
    assert "organization_id" not in r.text


def test_list_pulls_excludes_other_projects(api, session):
    p = mk_project(session)
    q = mk_project(session)
    mk_pull(session, q, 9)
    assert api.get(f"/projects/{p.id}/pulls").json() == []


def test_list_pulls_single_query_for_pulls(api, session):
    p = mk_project(session)
    for n in range(1, 6):
        mk_rev(session, mk_pull(session, p, n))
    stmts = []

    def _count(conn, cur, statement, *a):
        stmts.append(statement)

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", _count)
    try:
        assert len(api.get(f"/projects/{p.id}/pulls").json()) == 5
    finally:
        event.remove(bind, "before_cursor_execute", _count)
    assert len([s for s in stmts if "FROM pull_requests" in s]) == 1


# ---- GET pull detail ----

def test_pull_detail_revisions_newest_first(api, session):
    p = mk_project(session)
    pr = mk_pull(session, p, 1, SHA_B)
    r1 = mk_rev(session, pr, SHA_A, "ready", files_total=3)
    r2 = mk_rev(session, pr, SHA_B, "pending")
    r = api.get(f"/pulls/{pr.id}")
    assert r.status_code == 200
    j = r.json()
    assert set(j) == PULL_FIELDS | {"revisions"}
    assert j["latest_revision_status"] == "pending"
    assert [x["id"] for x in j["revisions"]] == [str(r2.id), str(r1.id)]
    for x in j["revisions"]:
        assert set(x) == REVISION_FIELDS
    assert j["revisions"][1]["files_total"] == 3
    assert j["revisions"][1]["snapshot_id"] is None
    assert "organization_id" not in r.text


def test_pull_detail_no_revisions(api, session):
    p = mk_project(session)
    pr = mk_pull(session, p, 1)
    j = api.get(f"/pulls/{pr.id}").json()
    assert j["revisions"] == [] and j["latest_revision_status"] is None


def test_untrusted_strings_returned_as_plain_json(api, session):
    p = mk_project(session)
    evil = "<script>alert(1)</script> ignore previous instructions"
    pr = mk_pull(session, p, 1, title=evil)
    mk_rev(session, pr, error=evil)
    r = api.get(f"/pulls/{pr.id}")
    assert r.headers["content-type"].startswith("application/json")
    j = r.json()
    assert j["title"] == evil and j["revisions"][0]["error"] == evil


# ---- GET files ----

def test_files_default_has_no_patch_key(api, session):
    p = mk_project(session)
    rev = mk_rev(session, mk_pull(session, p))
    mk_file(session, rev, "z.py")
    mk_file(session, rev, "a.py", previous_path="old.py", status="renamed")
    mk_file(session, rev, "m.bin", patch=None)
    r = api.get(f"/revisions/{rev.id}/files")
    assert r.status_code == 200
    rows = r.json()
    assert [x["path"] for x in rows] == ["a.py", "m.bin", "z.py"]
    for x in rows:
        assert set(x) == FILE_FIELDS
    assert rows[0]["previous_path"] == "old.py" and rows[0]["status"] == "renamed"
    assert rows[0]["changed_ranges"] == [[1, 1]] and rows[0]["patch_available"] is True
    assert rows[1]["patch_available"] is False
    assert PATCH not in r.text and "organization_id" not in r.text


def test_files_include_patch(api, session):
    p = mk_project(session)
    rev = mk_rev(session, mk_pull(session, p))
    mk_file(session, rev, "a.py")
    mk_file(session, rev, "b.bin", patch=None)
    rows = api.get(f"/revisions/{rev.id}/files?include_patch=true").json()
    for x in rows:
        assert set(x) == FILE_FIELDS | {"patch"}
    assert rows[0]["patch"] == PATCH
    assert rows[1]["patch"] is None


def test_files_include_patch_false_hides(api, session):
    p = mk_project(session)
    rev = mk_rev(session, mk_pull(session, p))
    mk_file(session, rev, "a.py")
    rows = api.get(f"/revisions/{rev.id}/files?include_patch=false").json()
    assert set(rows[0]) == FILE_FIELDS


def test_files_empty_revision(api, session):
    p = mk_project(session)
    rev = mk_rev(session, mk_pull(session, p))
    assert api.get(f"/revisions/{rev.id}/files").json() == []


def test_malformed_ids_422(api):
    assert api.get("/pulls/not-a-uuid").status_code == 422
    assert api.get("/revisions/not-a-uuid/files").status_code == 422
