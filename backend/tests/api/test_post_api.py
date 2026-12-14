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
