import secrets
import time

import jwt
import pytest

from app.auth import create_token, hash_password, verify_password
from app.config import get_settings

TEST_PASSWORD = "test-only-password-123"


@pytest.fixture(autouse=True)
def admin_hash(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))
    monkeypatch.setattr(get_settings(), "admin_password_hash", hash_password(TEST_PASSWORD))


def test_hash_and_verify():
    h = hash_password("abc")
    assert verify_password("abc", h)
    assert not verify_password("abd", h)
    assert not verify_password("abc", "")
    assert not verify_password("abc", "not-a-hash")


def test_login_wrong_password_401(client):
    r = client.post("/auth/login", json={"password": "nope"})
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid credentials"}


def test_login_unconfigured_hash_is_same_401(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password_hash", "")
    r = client.post("/auth/login", json={"password": TEST_PASSWORD})
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid credentials"}


def test_login_correct_password_returns_token(client):
    r = client.post("/auth/login", json={"password": TEST_PASSWORD})
    assert r.status_code == 200
    token = r.json()["token"]
    claims = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
    assert 11.9 * 3600 < claims["exp"] - time.time() <= 12 * 3600


def test_protected_route_requires_token(client):
    assert client.get("/auth/me").status_code == 401
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {create_token()}"})
    assert r.status_code == 200


def test_expired_token_401(client):
    s = get_settings()
    tok = jwt.encode({"sub": "admin", "exp": int(time.time()) - 10}, s.jwt_secret, algorithm="HS256")
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


@pytest.mark.parametrize("bad", ["garbage", "a.b.c", ""])
def test_malformed_token_401(client, bad):
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {bad}"})
    assert r.status_code == 401


def test_wrong_secret_and_non_bearer_401(client):
    tok = jwt.encode(
        {"sub": "admin", "exp": int(time.time()) + 100}, secrets.token_hex(32), algorithm="HS256"
    )
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Basic {tok}"}).status_code == 401


def test_hash_password_rejects_over_72_bytes():
    with pytest.raises(ValueError, match="72 bytes"):
        hash_password("x" * 73)
    assert hash_password("x" * 72)


def test_login_long_password_is_401(client):
    r = client.post("/auth/login", json={"password": "x" * 100})
    assert r.status_code == 401


@pytest.fixture
def short_secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", "short-secret")
    return "short-secret"


def test_short_secret_login_503(client, short_secret):
    r = client.post("/auth/login", json={"password": TEST_PASSWORD})
    assert r.status_code == 503
    assert r.json() == {"detail": "Authentication is not configured"}


def test_short_secret_me_503_even_with_validly_signed_token(client, short_secret):
    with pytest.warns(jwt.warnings.InsecureKeyLengthWarning):
        tok = jwt.encode(
            {"sub": "admin", "exp": int(time.time()) + 100}, short_secret, algorithm="HS256"
        )
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 503
    assert r.json() == {"detail": "Authentication is not configured"}
    assert client.get("/auth/me").status_code == 503


def test_short_secret_create_token_refuses(short_secret):
    with pytest.raises(Exception):
        create_token()
