import hashlib
import secrets
import uuid

import pytest
from sqlalchemy import select

from app.auth import create_token
from app.config import Settings, get_settings
from app.main import app
from app.models import Organization, PullRequestFile, Review, ReviewDraft
from app.review.post.render import default_draft_text

from .test_findings_api import mk_finding, mk_rev
from .test_review_api import mk_ai, mk_review

DRAFT_FIELDS = {"body", "is_default", "updated_at"}
PREVIEW_FIELDS = {"summary_body", "inline", "preview_hash", "write_enabled", "head_sha",
                  "warnings"}
INLINE_FIELDS = {"finding_id", "path", "line", "severity", "title", "body", "eligible",
                 "selected", "reason"}
FORBIDDEN = ("fingerprint", "organization_id", "revision_id")


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


def mk_files(session, rev, path="a.py", ranges=((1, 50),)):
    session.add(PullRequestFile(
        organization_id=rev.organization_id, revision_id=rev.id, path=path, status="modified",
        additions=1, deletions=0, patch_available=True, changed_ranges=[list(r) for r in ranges],
    ))
    session.flush()


def setup(session, **review_kw):
    rev = mk_rev(session)
    mk_review(session, rev, **review_kw)
    return rev


def url(rev, tail):
    return f"/revisions/{rev.id}/review/{tail}"


def test_draft_default_then_saved(api, session):
    rev = setup(session)
    r = api.get(url(rev, "draft"))
    assert r.status_code == 200
    assert set(r.json()) == DRAFT_FIELDS
    assert r.json() == {"body": "Please fix.", "is_default": True, "updated_at": None}

    r = api.put(url(rev, "draft"), json={"body": "  mine @bob  "})
    assert r.status_code == 200
    assert set(r.json()) == DRAFT_FIELDS
    assert r.json()["body"] == "mine @bob"  # stored stripped, raw (not neutralised)
    assert r.json()["is_default"] is False
    assert r.json()["updated_at"].endswith(("Z", "+00:00"))

    r = api.get(url(rev, "draft"))
    assert r.json()["body"] == "mine @bob"
    assert r.json()["is_default"] is False


def test_default_without_ai_lists_tool_findings(api, session):
    rev = setup(session, ai_status="failed", ai_change_request=None)
    f = mk_finding(session, rev, severity="high")
    mk_finding(session, rev, severity="high", line=3, in_diff=False)
    body = api.get(url(rev, "draft")).json()["body"]
    review = session.scalars(select(Review)).one()
    assert body == default_draft_text(review, [f])
    assert "a.py:1" in body


def test_put_idempotent_replace_and_seeded_hash_once(api, session):
    rev = setup(session)
    api.put(url(rev, "draft"), json={"body": "one"})
    d = session.scalars(select(ReviewDraft)).one()
    seeded = d.seeded_hash
    assert seeded == hashlib.sha256(b"Please fix.").hexdigest()
    first_at = d.updated_at

    r = api.put(url(rev, "draft"), json={"body": "two"})
    assert r.json()["body"] == "two"
    api.put(url(rev, "draft"), json={"body": "two"})
    session.expire_all()
    rows = list(session.scalars(select(ReviewDraft)))
    assert len(rows) == 1
    assert rows[0].body == "two"
    assert rows[0].seeded_hash == seeded
    assert rows[0].updated_at >= first_at
    assert rows[0].updated_at.tzinfo is not None


def test_put_validation(api, session):
    rev = setup(session)
    for payload in (
        {"body": ""}, {"body": "   \n\t "}, {"body": "x" * 20001}, {"body": "a\x00b"},
        {"body": "ok", "extra": 1}, {}, {"body": 5},
    ):
        assert api.put(url(rev, "draft"), json=payload).status_code == 422, payload
    assert api.put(url(rev, "draft"), json={"body": "x" * 20000}).status_code == 200
    assert api.put(url(rev, "draft"), json={"body": " " * 5 + "x" * 20000}).status_code == 200
    assert session.scalars(select(ReviewDraft)).one().body == "x" * 20000


def test_auth_required(client, session):
    rev = setup(session)
    assert client.get(url(rev, "draft")).status_code == 401
    assert client.put(url(rev, "draft"), json={"body": "x"}).status_code == 401
    assert client.get(url(rev, "preview")).status_code == 401


def test_preview_shape_and_draft(api, session):
    rev = setup(session)
    f = mk_finding(session, rev, severity="high", line=5)
    mk_files(session, rev)
    r = api.get(url(rev, "preview"))
    assert r.status_code == 200
    body = r.json()
    assert set(body) == PREVIEW_FIELDS
    assert body["head_sha"] == rev.head_sha
    assert body["write_enabled"] is False
    assert body["warnings"] == ["no draft saved, using default text"]
    assert len(body["inline"]) == 1
    item = body["inline"][0]
    assert set(item) == INLINE_FIELDS
    assert item["finding_id"] == str(f.id)
    assert item["eligible"] is True and item["selected"] is False and item["reason"] is None
    assert len(body["preview_hash"]) == 64
    dumped = r.text
    for word in FORBIDDEN:
        assert word not in dumped.replace("codeguard:finding fp=", "")

    h1 = body["preview_hash"]
    api.put(url(rev, "draft"), json={"body": "line one\nline two"})
    r2 = api.get(url(rev, "preview")).json()
    assert "> line one\n> line two" in r2["summary_body"]
    assert r2["preview_hash"] != h1
    assert r2["warnings"] == []


def test_preview_inline_selection_and_order(api, session):
    rev = setup(session)
    a = mk_finding(session, rev, severity="high", line=5)
    b = mk_finding(session, rev, severity="medium", line=6)
    mk_files(session, rev)
    base = api.get(url(rev, "preview")).json()["preview_hash"]
    ab = api.get(url(rev, "preview"), params=[("inline", str(a.id)), ("inline", str(b.id))])
    ba = api.get(url(rev, "preview"), params=[("inline", str(b.id)), ("inline", str(a.id))])
    only_a = api.get(url(rev, "preview"), params=[("inline", str(a.id))])
    assert ab.status_code == 200
    assert all(i["selected"] for i in ab.json()["inline"])
    assert ab.json()["preview_hash"] == ba.json()["preview_hash"]
    assert ab.json()["preview_hash"] != base
    assert only_a.json()["preview_hash"] not in (base, ab.json()["preview_hash"])
    assert [i["selected"] for i in only_a.json()["inline"]].count(True) == 1


def test_preview_unknown_and_other_revision_ids_warn(api, session):
    rev = setup(session)
    other = mk_rev(session)
    foreign = mk_finding(session, other, severity="high")
    r = api.get(url(rev, "preview"),
                params=[("inline", str(uuid.uuid4())), ("inline", str(foreign.id))])
    assert r.status_code == 200
    assert "unknown inline id ignored" in r.json()["warnings"]
    assert r.json()["inline"] == []


def test_preview_ai_finding_not_in_diff_range(api, session):
    rev = setup(session)
    ai = mk_ai(session, rev, severity="high", line=99)
    mk_files(session, rev)
    item = api.get(url(rev, "preview"), params=[("inline", str(ai.id))]).json()["inline"][0]
    assert item["eligible"] is False and item["selected"] is False
    assert item["reason"] == "outside changed lines"


def test_preview_inline_validation(api, session):
    rev = setup(session)
    assert api.get(url(rev, "preview"), params=[("inline", "nope")]).status_code == 422
    ids = [("inline", str(uuid.uuid4())) for _ in range(100)]
    assert api.get(url(rev, "preview"), params=ids).status_code == 200
    ids.append(("inline", str(uuid.uuid4())))
    assert api.get(url(rev, "preview"), params=ids).status_code == 422


def test_write_enabled_mirrors_setting(api, session):
    rev = setup(session)
    app.dependency_overrides[get_settings] = lambda: Settings(github_write_enabled=True)
    try:
        assert api.get(url(rev, "preview")).json()["write_enabled"] is True
    finally:
        app.dependency_overrides.pop(get_settings, None)
    assert api.get(url(rev, "preview")).json()["write_enabled"] is False


def test_404s(api, session):
    rev = setup(session)
    no_review = mk_rev(session)
    org = Organization(name="other")
    session.add(org)
    session.flush()
    foreign = mk_rev(session, org)
    mk_review(session, foreign)
    for tail in ("draft", "preview"):
        r = api.get(f"/revisions/{uuid.uuid4()}/review/{tail}")
        assert (r.status_code, r.json()) == (404, {"detail": "revision not found"})
        r = api.get(url(foreign, tail))
        assert (r.status_code, r.json()) == (404, {"detail": "revision not found"})
        r = api.get(url(no_review, tail))
        assert (r.status_code, r.json()) == (404, {"detail": "no review yet"})
    r = api.put(f"/revisions/{uuid.uuid4()}/review/draft", json={"body": "x"})
    assert r.json() == {"detail": "revision not found"}
    assert api.put(url(foreign, "draft"), json={"body": "x"}).status_code == 404
    r = api.put(url(no_review, "draft"), json={"body": "x"})
    assert (r.status_code, r.json()) == (404, {"detail": "no review yet"})
    assert api.get(url(rev, "draft")).status_code == 200
    assert session.scalars(select(ReviewDraft)).first() is None


def test_draft_responses_have_no_forbidden_fields(api, session):
    rev = setup(session)
    for r in (api.get(url(rev, "draft")), api.put(url(rev, "draft"), json={"body": "x"})):
        assert not set(r.json()) & set(FORBIDDEN)


def test_put_and_preview_do_not_touch_github(api, session):
    # conftest's write guard fails any GitHub write or request; none may be attempted.
    rev = setup(session)
    assert api.put(url(rev, "draft"), json={"body": "x"}).status_code == 200
    assert api.get(url(rev, "preview")).status_code == 200


# ---- approve (POST /review/post) and posted status ----

from datetime import datetime, timedelta, timezone  # noqa: E402

from app.models import Job, PostedComment, Project, PullRequest  # noqa: E402
from app.review.jobs import enqueue  # noqa: E402

POSTED_FIELDS = {"summary", "inline", "last_job"}
SUMMARY_FIELDS = {"status", "github_comment_id", "posted_at", "error"}
POSTED_INLINE_FIELDS = {"finding_id", "path", "line", "status", "error"}
JOB_FIELDS = {"status", "last_error", "updated_at"}


@pytest.fixture
def write_on():
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(
        update={"github_write_enabled": True})
    yield
    app.dependency_overrides.pop(get_settings, None)


def preview_hash(api, rev, ids=()):
    r = api.get(url(rev, "preview"), params=[("inline", str(i)) for i in ids])
    assert r.status_code == 200
    return r.json()["preview_hash"]


def approve(api, rev, h, ids=()):
    return api.post(url(rev, "post"),
                    json={"preview_hash": h, "inline_finding_ids": [str(i) for i in ids]})


def post_jobs(session):
    session.expire_all()
    return list(session.scalars(select(Job).where(Job.kind == "post_review")))


def test_approve_queues_one_job_per_pull_request(api, session, write_on):
    rev = setup(session)
    a = mk_finding(session, rev, severity="high", line=5)
    b = mk_finding(session, rev, severity="medium", line=6)
    mk_files(session, rev)
    h = preview_hash(api, rev, [a.id, b.id])
    r = approve(api, rev, h, [b.id, a.id, a.id])
    assert r.status_code == 202
    assert set(r.json()) == {"queued", "job_id"}
    assert r.json()["queued"] is True
    [job] = post_jobs(session)
    assert str(job.id) == r.json()["job_id"]
    assert job.status == "queued"
    assert job.dedupe_key == f"post:{rev.pull_request_id}"
    assert job.payload == {"revision_id": str(rev.id), "preview_hash": h,
                           "inline_ids": [str(b.id), str(a.id)]}

    again = approve(api, rev, h, [a.id, b.id])
    assert (again.status_code, again.json()) == (409, {"detail": "post in progress"})
    assert len(post_jobs(session)) == 1

    job.status = "running"
    session.flush()
    again = approve(api, rev, h, [a.id, b.id])
    assert (again.status_code, again.json()) == (409, {"detail": "post in progress"})

    for finished in ("done", "failed"):
        post_jobs(session)[-1].status = finished
        session.flush()
        r = approve(api, rev, h, [a.id, b.id])
        assert r.status_code == 202 and r.json()["queued"] is True
    assert sorted(j.status for j in post_jobs(session)) == ["done", "failed", "queued"]


def test_approve_without_inline_ids(api, session, write_on):
    rev = setup(session)
    h = preview_hash(api, rev)
    r = api.post(url(rev, "post"), json={"preview_hash": h})
    assert r.status_code == 202
    assert post_jobs(session)[0].payload["inline_ids"] == []


def test_approve_100_ids_accepted(api, session, write_on):
    rev = setup(session)
    ids = [uuid.uuid4() for _ in range(100)]
    h = preview_hash(api, rev, ids)
    assert approve(api, rev, h, ids).status_code == 202


def test_approve_write_disabled_is_checked_first(api, session):
    rev = setup(session)
    h = preview_hash(api, rev)
    project = session.get(Project, session.get(PullRequest, rev.pull_request_id).project_id)
    for bad_hash in (h, "0" * 64):
        r = approve(api, rev, bad_hash)
        assert (r.status_code, r.json()) == (409, {"detail": "write disabled"})
    project.github_repo = None
    session.flush()
    r = approve(api, rev, "0" * 64)
    assert (r.status_code, r.json()) == (409, {"detail": "write disabled"})
    assert post_jobs(session) == []


def test_approve_not_github_before_preview_changed(api, session, write_on):
    rev = setup(session)
    h = preview_hash(api, rev)
    project = session.get(Project, session.get(PullRequest, rev.pull_request_id).project_id)
    project.github_repo = None
    session.flush()
    for any_hash in (h, "0" * 64):
        r = approve(api, rev, any_hash)
        assert (r.status_code, r.json()) == (409, {"detail": "not a github project"})
    assert post_jobs(session) == []


def test_approve_preview_changed(api, session, write_on):
    rev = setup(session)
    a = mk_finding(session, rev, severity="high", line=5)
    mk_files(session, rev)
    h = preview_hash(api, rev, [a.id])
    for args in (("0" * 64, [a.id]), (h, []), (h.upper(), [a.id])):
        r = approve(api, rev, *args)
        assert (r.status_code, r.json()) == (409, {"detail": "preview changed"})
    api.put(url(rev, "draft"), json={"body": "edited"})
    r = approve(api, rev, h, [a.id])
    assert (r.status_code, r.json()) == (409, {"detail": "preview changed"})
    assert post_jobs(session) == []
    assert approve(api, rev, preview_hash(api, rev, [a.id]), [a.id]).status_code == 202


@pytest.mark.parametrize("payload", [
    {},
    {"inline_finding_ids": []},
    {"preview_hash": "a" * 63},
    {"preview_hash": "a" * 65},
    {"preview_hash": "g" * 64},
    {"preview_hash": " " + "a" * 63},
    {"preview_hash": "a" * 64 + "\n"},
    {"preview_hash": 5},
    {"preview_hash": None},
    {"preview_hash": "a" * 64, "extra": 1},
    {"preview_hash": "a" * 64, "inline_finding_ids": ["nope"]},
    {"preview_hash": "a" * 64, "inline_finding_ids": "x"},
    {"preview_hash": "a" * 64, "inline_finding_ids": [str(uuid.uuid4()) for _ in range(101)]},
])
def test_approve_validation(api, session, write_on, payload):
    rev = setup(session)
    assert api.post(url(rev, "post"), json=payload).status_code == 422
    assert post_jobs(session) == []


def test_approve_and_posted_require_login(client, session):
    rev = setup(session)
    assert client.post(url(rev, "post"), json={"preview_hash": "a" * 64}).status_code == 401
    assert client.get(url(rev, "posted")).status_code == 401


def test_approve_and_posted_404s(api, session, write_on):
    no_review = mk_rev(session)
    org = Organization(name="other")
    session.add(org)
    session.flush()
    foreign = mk_rev(session, org)
    mk_review(session, foreign)
    body = {"preview_hash": "a" * 64}
    for tail, call in (("post", lambda u: api.post(u, json=body)), ("posted", api.get)):
        r = call(f"/revisions/{uuid.uuid4()}/review/{tail}")
        assert (r.status_code, r.json()) == (404, {"detail": "revision not found"})
        r = call(url(foreign, tail))
        assert (r.status_code, r.json()) == (404, {"detail": "revision not found"})
        r = call(url(no_review, tail))
        assert (r.status_code, r.json()) == (404, {"detail": "no review yet"})
    assert post_jobs(session) == []


def test_approve_and_posted_do_not_touch_github(api, session, write_on):
    # conftest's write guard fails any GitHub write or request; none may be attempted.
    rev = setup(session)
    assert approve(api, rev, preview_hash(api, rev)).status_code == 202
    assert api.get(url(rev, "posted")).status_code == 200


def test_posted_empty(api, session):
    rev = setup(session)
    r = api.get(url(rev, "posted"))
    assert r.status_code == 200
    assert r.json() == {"summary": None, "inline": [], "last_job": None}


def mk_posted(session, rev, kind, key, **kw):
    row = PostedComment(
        organization_id=rev.organization_id, pull_request_id=rev.pull_request_id,
        revision_id=rev.id, kind=kind, dedupe_key=key, body_hash="h" * 64,
        status=kw.pop("status", "posted"), **kw,
    )
    session.add(row)
    session.flush()
    return row


def test_posted_shapes_and_mapping(api, session):
    rev = setup(session)
    f = mk_finding(session, rev, severity="high", line=5)
    older = setup(session)  # another pull request: its rows and jobs are not shown
    at = datetime(2030, 1, 2, tzinfo=timezone.utc)
    mk_posted(session, rev, "summary", "summary", github_comment_id=77, posted_at=at)
    mk_posted(session, rev, "inline", f.fingerprint, path="a.py", line=5, posted_at=at)
    mk_posted(session, rev, "inline", "9" * 64, path="b.py", line=2, status="failed",
              error="github: rejected")
    mk_posted(session, older, "inline", f.fingerprint, path="x.py", line=1)
    first = enqueue(session, "post_review", f"post:{rev.pull_request_id}", {})
    first.status, first.last_error = "failed", "github: rate limited"
    first.created_at = at
    session.flush()
    newest = enqueue(session, "post_review", f"post:{rev.pull_request_id}", {})
    newest.status, newest.last_error = "failed", "superseded: head moved"
    newest.created_at = at + timedelta(minutes=1)
    newest.run_after = at + timedelta(minutes=2)
    session.flush()
    enqueue(session, "post_review", f"post:{older.pull_request_id}", {})

    r = api.get(url(rev, "posted"))
    assert r.status_code == 200
    body = r.json()
    assert set(body) == POSTED_FIELDS
    assert set(body["summary"]) == SUMMARY_FIELDS
    assert body["summary"]["status"] == "posted"
    assert body["summary"]["github_comment_id"] == 77
    assert body["summary"]["error"] is None
    assert datetime.fromisoformat(body["summary"]["posted_at"]) == at
    assert [set(i) for i in body["inline"]] == [POSTED_INLINE_FIELDS] * 2
    assert body["inline"] == [
        {"finding_id": str(f.id), "path": "a.py", "line": 5, "status": "posted",
         "error": None},
        {"finding_id": None, "path": "b.py", "line": 2, "status": "failed",
         "error": "github: rejected"},
    ]
    assert set(body["last_job"]) == JOB_FIELDS
    assert body["last_job"]["status"] == "failed"
    assert body["last_job"]["last_error"] == "superseded: head moved"
    assert datetime.fromisoformat(body["last_job"]["updated_at"]) == at + timedelta(minutes=2)
    for word in ("fingerprint", "organization_id", "dedupe_key", f.fingerprint, "h" * 64):
        assert word not in r.text

    other = api.get(url(older, "posted")).json()
    assert other["summary"] is None
    assert other["inline"] == [{"finding_id": None, "path": "x.py", "line": 1,
                                "status": "posted", "error": None}]
    assert other["last_job"]["status"] == "queued"
