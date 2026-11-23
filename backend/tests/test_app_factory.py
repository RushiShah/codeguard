import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app, create_app

DEFAULT_HOSTS = ["127.0.0.1", "localhost"]


def _client(base_url="http://localhost", **overrides):
    settings = Settings(_env_file=None, allowed_hosts=DEFAULT_HOSTS, **overrides)
    return TestClient(create_app(settings), base_url=base_url)


def test_production_default_hosts_exclude_testserver():
    assert Settings.model_fields["allowed_hosts"].default == DEFAULT_HOSTS


def test_evil_host_rejected_400():
    with _client() as c:
        r = c.get("/health", headers={"Host": "evil.example"})
    assert r.status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "127.0.0.1", "localhost", "localhost:8000"])
def test_local_hosts_allowed(host):
    with _client() as c:
        assert c.get("/health", headers={"Host": host}).status_code == 200


def test_host_checked_before_upload_gate_auth():
    with _client() as c:
        path = "/projects/00000000-0000-0000-0000-000000000000/snapshots/zip"
        evil = c.post(path, headers={"Host": "evil.example"}, content=b"x")
        assert evil.status_code == 400
        # sanity: with a good host the request reaches the gate's auth (503: no secret set)
        assert c.post(path, content=b"x").status_code in (401, 503)


def test_allowed_hosts_env_is_json(monkeypatch):
    monkeypatch.setenv("ALLOWED_HOSTS", '["a.example", "b.example"]')
    assert Settings(_env_file=None).allowed_hosts == ["a.example", "b.example"]


def test_docs_disabled_by_default():
    assert Settings(_env_file=None).enable_docs is False
    with _client() as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert c.get(path).status_code == 404


def test_docs_enabled_by_setting():
    with _client(enable_docs=True) as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert c.get(path).status_code == 200


def test_module_app_has_docs_off(client):
    assert client.get("/docs").status_code == 404
    assert app.docs_url is None
