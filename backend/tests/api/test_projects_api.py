import io
import json
import secrets
import uuid
import zipfile

import pytest
from sqlalchemy import func, select

from app.api.projects import get_github_fetcher, get_store
from app.auth import create_token
from app.config import get_settings
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
)
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.main import app
from app.models import Snapshot

GH_TOKEN = "ghp_" + "A1b2C3d4" * 4
SNAP_FIELDS = {
    "id", "project_id", "source_ref", "status", "stack", "file_count", "total_bytes", "created_at",
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(s, "github_token", GH_TOKEN)


@pytest.fixture
def snap_dir(tmp_path):
    d = tmp_path / "snaps"
    d.mkdir()
    return d


@pytest.fixture
def api(client, snap_dir):
    app.dependency_overrides[get_store] = lambda: LocalSnapshotStore(snap_dir)
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


@pytest.fixture
def fetcher():
    state = {"result": None, "raises": None, "calls": []}

    def _fetch(repo, ref, token):
        state["calls"].append((repo, ref, token))
        if state["raises"]:
            raise state["raises"]
        return state["result"]

    app.dependency_overrides[get_github_fetcher] = lambda: _fetch
    return state


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


LARAVEL = {
    "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}).encode(),
    "artisan": b"#!/usr/bin/env php\n",
    "app/Http/Controllers/HomeController.php": b"<?php\nclass HomeController {}\n",
    "SECRET_MARKER.txt": b"top-secret-file-contents",
}


def mk_project(api, source_type="zip", **extra):
    body = {"name": "demo", "source_type": source_type, **extra}
    if source_type == "github" and "github_repo" not in extra:
        body["github_repo"] = "octo/repo"
    r = api.post("/projects", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def upload(api, pid, data, name="a.zip"):
    return api.post(
        f"/projects/{pid}/snapshots/zip", files={"file": (name, data, "application/zip")}
    )


def count_snapshots(session):
    return session.scalar(select(func.count()).select_from(Snapshot))


def snap_dir_empty(d):
    return not any(d.iterdir())


# ---- projects ----

def test_create_list_get_project(api):
    p = mk_project(api)
    assert p["privacy_mode"] == "full_ai"
    assert p["github_repo"] is None
    assert api.get("/projects").json()[0]["id"] == p["id"]
    got = api.get(f"/projects/{p['id']}")
    assert got.status_code == 200 and got.json() == p
    assert "organization_id" not in p


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "source_type": "github"},
        {"name": "x", "source_type": "zip", "github_repo": "a/b"},
        {"name": "x", "source_type": "github", "github_repo": "not a repo"},
        {"name": "x", "source_type": "github", "github_repo": "../x"},
        {"name": "x", "source_type": "github", "github_repo": "a/.."},
        {"name": "x", "source_type": "zip", "privacy_mode": "bogus"},
        {"name": "x", "source_type": "svn"},
        {"name": "  ", "source_type": "zip"},
    ],
)
def test_project_validation_422(api, body):
    assert api.post("/projects", json=body).status_code == 422


def test_project_tools_only_and_github(api):
    p = mk_project(api, "github", github_repo="o/r", privacy_mode="tools_only")
    assert p["privacy_mode"] == "tools_only" and p["github_repo"] == "o/r"


def test_unknown_and_malformed_ids(api):
    missing = uuid.uuid4()
    assert api.get(f"/projects/{missing}").status_code == 404
    assert api.get(f"/snapshots/{missing}").status_code == 404
    assert api.get(f"/projects/{missing}/snapshots").status_code == 404
    assert upload(api, missing, make_zip({})).status_code == 404
    assert api.post(f"/projects/{missing}/snapshots/github", json={}).status_code == 404
    assert api.get("/projects/not-a-uuid").status_code == 422
    assert api.get("/snapshots/not-a-uuid").status_code == 422


# ---- zip upload ----

def test_zip_upload_laravel(api, snap_dir):
    p = mk_project(api)
    r = upload(api, p["id"], make_zip(LARAVEL))
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == SNAP_FIELDS
    assert body["stack"]["ecosystems"] == ["php"]
    assert "laravel" in body["stack"]["frameworks"]
    assert body["file_count"] == len(LARAVEL)
    assert body["status"] == "ready"
    assert body["project_id"] == p["id"]
    assert body["source_ref"].startswith("zip:") and len(body["source_ref"]) == 4 + 12
    assert "top-secret-file-contents" not in r.text
    assert "organization_id" not in r.text
    got = api.get(f"/snapshots/{body['id']}")
    assert got.status_code == 200 and got.json() == body
    assert (snap_dir / body["id"] / "artisan").exists()


def test_same_zip_twice_gives_two_snapshots(api):
    p = mk_project(api)
    data = make_zip(LARAVEL)
    a = upload(api, p["id"], data).json()
    b = upload(api, p["id"], data).json()
    assert a["id"] != b["id"] and a["source_ref"] == b["source_ref"]
    listed = api.get(f"/projects/{p['id']}/snapshots").json()
    assert [s["id"] for s in listed] == [b["id"], a["id"]]


def test_empty_zip(api):
    p = mk_project(api)
    r = upload(api, p["id"], make_zip({}))
    assert r.status_code == 201, r.text
    assert r.json()["stack"]["ecosystems"] == []
    assert r.json()["file_count"] == 0


def test_listing_newest_first(api):
    p = mk_project(api)
    ids = [upload(api, p["id"], make_zip({f"f{i}.txt": b"x"})).json()["id"] for i in range(3)]
    listed = [s["id"] for s in api.get(f"/projects/{p['id']}/snapshots").json()]
    assert listed == ids[::-1]


def test_traversal_zip_422_leaves_nothing(api, session, snap_dir):
    p = mk_project(api)
    before = count_snapshots(session)
    r = upload(api, p["id"], make_zip({"ok.txt": b"x", "../evil.txt": b"y"}))
    assert r.status_code == 422
    assert "Traceback" not in r.text and "File \"" not in r.text
    assert set(r.json()) == {"detail"}
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


def test_unsafe_name_error_has_no_traceback(api):
    p = mk_project(api)
    r = upload(api, p["id"], make_zip({"/abs/path.txt": b"y"}))
    assert r.status_code == 422
    assert "Traceback" not in r.text and "File \"" not in r.text


def test_not_a_zip_422(api, session, snap_dir):
    p = mk_project(api)
    before = count_snapshots(session)
    r = upload(api, p["id"], b"this is definitely not a zip archive")
    assert r.status_code == 422
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


def test_over_limit_413(api, monkeypatch, session, snap_dir):
    monkeypatch.setattr(get_settings(), "max_zip_bytes", 1000)
    p = mk_project(api)
    before = count_snapshots(session)
    data = make_zip({"big.bin": secrets.token_bytes(5000)})
    assert len(data) > 1000
    r = upload(api, p["id"], data)
    assert r.status_code == 413
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


def test_too_many_entries_413(api, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_zip_entries", 2)
    p = mk_project(api)
    r = upload(api, p["id"], make_zip({f"f{i}": b"x" for i in range(5)}))
    assert r.status_code == 413


def test_missing_content_length_411(api):
    p = mk_project(api)

    def gen():
        yield b"--x\r\n"
        yield b"junk"

    r = api.post(
        f"/projects/{p['id']}/snapshots/zip",
        content=gen(),
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert r.status_code == 411
    assert r.json() == {"detail": "Content-Length required"}


def test_declared_content_length_over_limit_413_before_parsing(api, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_zip_bytes", 1000)
    p = mk_project(api)
    r = api.post(
        f"/projects/{p['id']}/snapshots/zip",
        content=b"not even multipart",
        headers={
            "Content-Type": "multipart/form-data; boundary=x",
            "Content-Length": str(1000 + 1024 * 1024 + 1),
        },
    )
    assert r.status_code == 413
    assert r.json() == {"detail": "Archive is too large"}


def test_zip_endpoint_on_github_project_409(api):
    p = mk_project(api, "github")
    assert upload(api, p["id"], make_zip({})).status_code == 409


# ---- github ----

def test_github_snapshot(api, fetcher, snap_dir):
    p = mk_project(api, "github", github_repo="octo/repo")
    sha = "a" * 40
    fetcher["result"] = FetchResult(
        sha,
        [RawFile("package.json", b"{}"), RawFile("src/a.js", b"1")],
        [{"path": "big.bin", "reason": "too_large"}],
    )
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={"ref": "main"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["source_ref"] == sha
    assert body["file_count"] == 2
    assert {"path": "big.bin", "reason": "too_large"} in body["stack"]["skipped_paths"]
    assert fetcher["calls"] == [("octo/repo", "main", GH_TOKEN)]
    assert GH_TOKEN not in r.text


def test_github_snapshot_without_body(api, fetcher):
    p = mk_project(api, "github")
    fetcher["result"] = FetchResult("b" * 40, [], [])
    r = api.post(f"/projects/{p['id']}/snapshots/github")
    assert r.status_code == 201, r.text
    assert fetcher["calls"][0][1] is None


def test_github_bad_ref_422(api, fetcher):
    p = mk_project(api, "github")
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={"ref": "--evil"})
    assert r.status_code == 422
    assert fetcher["calls"] == []


@pytest.mark.parametrize(
    "exc,status",
    [
        (GitHubNotFound("x"), 404),
        (GitHubAuthError("bad token " + GH_TOKEN), 502),
        (GitHubRateLimited("x"), 429),
        (GitHubUnavailable("x"), 502),
    ],
)
def test_github_errors_mapped(api, fetcher, session, snap_dir, exc, status):
    p = mk_project(api, "github")
    fetcher["raises"] = exc
    before = count_snapshots(session)
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={})
    assert r.status_code == status
    assert GH_TOKEN not in r.text and "Traceback" not in r.text
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


def test_github_token_unset_503(api, fetcher, monkeypatch):
    monkeypatch.setattr(get_settings(), "github_token", None)
    p = mk_project(api, "github")
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={})
    assert r.status_code == 503
    assert r.json() == {"detail": "GitHub is not configured"}
    assert GH_TOKEN not in r.text
    assert fetcher["calls"] == []


def test_github_endpoint_on_zip_project_409(api, fetcher):
    p = mk_project(api, "zip")
    assert api.post(f"/projects/{p['id']}/snapshots/github", json={}).status_code == 409


def test_github_build_failure_leaves_nothing(api, fetcher, session, snap_dir):
    p = mk_project(api, "github")
    # duplicate paths make the builder raise ValueError after validation: route must clean up
    fetcher["result"] = FetchResult("c" * 40, [RawFile("a.txt", b"1"), RawFile("a.txt", b"2")], [])
    before = count_snapshots(session)
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={})
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid archive contents"}
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


# ---- auth ----

def test_unauthenticated_401_everywhere(client):
    pid = uuid.uuid4()
    calls = [
        ("post", "/projects", {"json": {"name": "x", "source_type": "zip"}}),
        ("get", "/projects", {}),
        ("get", f"/projects/{pid}", {}),
        ("post", f"/projects/{pid}/snapshots/zip", {"files": {"file": ("a.zip", b"x")}}),
        ("post", f"/projects/{pid}/snapshots/github", {"json": {}}),
        ("get", f"/projects/{pid}/snapshots", {}),
        ("get", f"/snapshots/{pid}", {}),
    ]
    for method, url, kw in calls:
        assert getattr(client, method)(url, **kw).status_code == 401, (method, url)



# ---- path length ----

def test_zip_with_1025_char_path_is_422_not_500(api, session, snap_dir):
    p = mk_project(api)
    before = count_snapshots(session)
    name = "/".join(["d" * 200] * 5 + ["e" * 20])
    assert len(name) == 1025
    r = upload(api, p["id"], make_zip({name: b"x"}))
    assert r.status_code == 422
    assert r.json() == {"detail": "Archive contains unsafe entries"}
    assert count_snapshots(session) == before
    assert snap_dir_empty(snap_dir)


def test_zip_with_400_char_path_builds_snapshot(api, snap_dir):
    p = mk_project(api)
    name = "/".join(["d" * 100] * 3 + ["f" * 96])
    r = upload(api, p["id"], make_zip({name: b"deep", "top.txt": b"t"}))
    assert r.status_code == 201, r.text
    sid = uuid.UUID(r.json()["id"])
    assert LocalSnapshotStore(snap_dir).get(sid, name) == b"deep"


def test_github_with_400_char_path_builds_snapshot(api, fetcher, snap_dir):
    p = mk_project(api, "github")
    name = "/".join(["d" * 100] * 3 + ["f" * 96])
    fetcher["result"] = FetchResult("c" * 40, [RawFile(name, b"deep")], [])
    r = api.post(f"/projects/{p['id']}/snapshots/github", json={})
    assert r.status_code == 201, r.text
    sid = uuid.UUID(r.json()["id"])
    assert LocalSnapshotStore(snap_dir).get(sid, name) == b"deep"
