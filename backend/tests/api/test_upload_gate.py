import asyncio
import json
import secrets
import uuid

import pytest
from sqlalchemy import func, select

from app.api.projects import get_store
from app.auth import create_token
from app.config import get_settings
from app.ingestion.store import LocalSnapshotStore
from app.main import app
from app.models import Snapshot

from .test_projects_api import (  # noqa: F401  (fixtures + helpers)
    LARAVEL,
    _settings,
    api,
    count_snapshots,
    make_zip,
    mk_project,
    snap_dir,
    snap_dir_empty,
    upload,
)

MP = {"content-type": "multipart/form-data; boundary=x"}
_CRLF = bytes([13, 10])
PREAMBLE = (
    b"--x" + _CRLF
    + b'Content-Disposition: form-data; name="file"; filename="a.zip"' + _CRLF + _CRLF
)


def asgi_call(headers, body_chunks=(), path=None, method="POST"):
    """Drive the app at the ASGI layer. Returns (status, json body, receive call count)."""
    path = path or f"/projects/{uuid.uuid4()}/snapshots/zip"
    sent = []
    chunks = list(body_chunks)
    calls = {"n": 0}

    async def receive():
        calls["n"] += 1
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "root_path": "", "scheme": "http",
        "query_string": b"", "server": ("testserver", 80), "client": ("t", 1),
        "headers": [(k.lower().encode(), v.encode()) for k, v in {"host": "testserver", **headers}.items()],
    }
    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(raw), calls["n"]


def bearer():
    return {"authorization": f"Bearer {create_token()}"}


def test_unauthenticated_401_before_body_read(client):
    status, body, receives = asgi_call({**MP, "content-length": "10"}, [b"x" * 10])
    assert (status, body) == (401, {"detail": "Not authenticated"})
    assert receives == 0
    status, body, receives = asgi_call({**MP, "transfer-encoding": "chunked"}, [b"x"])
    assert (status, body) == (401, {"detail": "Not authenticated"})
    assert receives == 0


def test_bad_token_401(client):
    status, body, receives = asgi_call(
        {**MP, "content-length": "10", "authorization": "Bearer not.a.token"}, [b"x" * 10]
    )
    assert (status, body) == (401, {"detail": "Not authenticated"})
    assert receives == 0


def test_weak_secret_503(client, monkeypatch):
    token = create_token()
    monkeypatch.setattr(get_settings(), "jwt_secret", "short")
    status, body, receives = asgi_call(
        {**MP, "content-length": "10", "authorization": f"Bearer {token}"}, [b"x" * 10]
    )
    assert (status, body) == (503, {"detail": "Authentication is not configured"})
    assert receives == 0


def test_transfer_encoding_with_small_content_length_411(client):
    status, body, receives = asgi_call(
        {**MP, **bearer(), "transfer-encoding": "chunked", "content-length": "5"}, [b"x" * 100]
    )
    assert (status, body) == (411, {"detail": "Content-Length required"})
    assert receives == 0


def test_missing_content_length_411(client):
    status, body, receives = asgi_call({**MP, **bearer()}, [b"x"])
    assert (status, body) == (411, {"detail": "Content-Length required"})
    assert receives == 0


def test_oversize_declared_413(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_zip_bytes", 1000)
    status, body, receives = asgi_call(
        {**MP, **bearer(), "content-length": str(1000 + 1024 * 1024 + 1)}, [b"x"]
    )
    assert (status, body) == (413, {"detail": "Archive is too large"})
    assert receives == 0


def test_aborts_when_body_exceeds_declared_length(client):
    status, body, _ = asgi_call(
        {**MP, **bearer(), "content-length": "100"}, [PREAMBLE, b"x" * 60, b"x" * 60]
    )
    assert (status, body) == (413, {"detail": "Archive is too large"})


def test_aborts_when_body_exceeds_hard_cap(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_zip_bytes", 10)
    cap = 10 + 1024 * 1024
    status, body, _ = asgi_call(
        {**MP, **bearer(), "content-length": str(cap)}, [PREAMBLE, b"x" * cap, b"x"]
    )
    assert (status, body) == (413, {"detail": "Archive is too large"})


def test_disconnect_mid_body_does_not_hang(client):
    # declared 100 but only 10 bytes then a disconnect: must return promptly
    status, _body, _ = asgi_call({**MP, **bearer(), "content-length": "100"}, [b"x" * 10])
    assert status >= 400


def test_valid_small_upload_passes_through(api):
    p = mk_project(api)
    assert upload(api, p["id"], make_zip({"a.txt": b"1"})).status_code == 201


def test_trailing_slash_path_is_gated(client):
    status, body, receives = asgi_call(
        {**MP, "content-length": "10"}, [b"x" * 10], path=f"/projects/{uuid.uuid4()}/snapshots/zip/"
    )
    assert status == 401 and receives == 0


# ---- error mapping and cleanup ----

def test_commit_failure_cleans_files_and_returns_fixed_500(api, session, snap_dir, monkeypatch):
    p = mk_project(api)
    before = count_snapshots(session)

    def boom():
        raise RuntimeError("commit exploded with secret detail")

    monkeypatch.setattr(session, "commit", boom)
    r = upload(api, p["id"], make_zip(LARAVEL))
    monkeypatch.undo()
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal error"}
    assert snap_dir_empty(snap_dir)
    assert count_snapshots(session) == before


def test_commit_failure_cleanup_error_does_not_mask(api, session, snap_dir, monkeypatch):
    p = mk_project(api)

    class BadStore(LocalSnapshotStore):
        def delete_snapshot(self, snapshot_id):
            raise OSError("cannot delete")

    app.dependency_overrides[get_store] = lambda: BadStore(snap_dir)

    def boom():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(session, "commit", boom)
    r = upload(api, p["id"], make_zip(LARAVEL))
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal error"}


def test_zip_error_details_and_no_filename_leak(api):
    p = mk_project(api)
    r = upload(api, p["id"], make_zip({"../evil.txt": b"y"}), name="my-secret-upload-name.zip")
    assert r.status_code == 422
    assert r.json() == {"detail": "Archive contains unsafe entries"}
    assert "my-secret-upload-name" not in r.text and "evil" not in r.text
    assert "Traceback" not in r.text
    r = upload(api, p["id"], b"not a zip", name="another-name.zip")
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid or unsupported archive"}
    assert "another-name" not in r.text


def test_zip_413_details(api, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_zip_entries", 2)
    p = mk_project(api)
    r = upload(api, p["id"], make_zip({f"f{i}": b"x" for i in range(5)}))
    assert r.status_code == 413
    assert r.json() == {"detail": "Archive contains too many entries"}
    monkeypatch.setattr(get_settings(), "max_zip_entries", 50_000)
    monkeypatch.setattr(get_settings(), "max_zip_bytes", 1000)
    r = upload(api, p["id"], make_zip({"big.bin": secrets.token_bytes(5000)}))
    assert r.status_code == 413
    assert r.json() == {"detail": "Archive is too large"}


def test_unexpected_ingest_error_is_generic_500(api, monkeypatch):
    p = mk_project(api)

    def boom(*a, **k):
        raise OSError("disk exploded at /secret/path")

    monkeypatch.setattr("app.api.projects.read_zip", boom)
    r = upload(api, p["id"], make_zip({"a": b"1"}))
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal error"}
    assert "secret" not in r.text and "Traceback" not in r.text


# ---- default org race ----

def test_default_org_lost_race_reselects(session, monkeypatch):
    from app import org as org_mod
    from app.models import Organization

    existing = Organization(name=org_mod.DEFAULT_ORG_NAME)
    session.add(existing)
    session.flush()
    real = org_mod._find
    calls = {"n": 0}

    def racy(s):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(s)

    monkeypatch.setattr(org_mod, "_find", racy)
    got = org_mod.get_or_create_default_org(session)
    assert got.id == existing.id
    n = session.scalar(
        select(func.count()).select_from(Organization).where(Organization.name == "default")
    )
    assert n == 1
    assert calls["n"] == 2
