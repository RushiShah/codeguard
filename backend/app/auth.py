import time

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.config import get_settings

ALGORITHM = "HS256"
TOKEN_TTL_SECONDS = 12 * 3600
SUBJECT = "admin"

router = APIRouter(prefix="/auth", tags=["auth"])
_bearer = HTTPBearer(auto_error=False)

# Valid bcrypt hash of a random value, used to keep timing uniform when no hash is configured.
_DUMMY_HASH = bcrypt.hashpw(b"codeguard-dummy", bcrypt.gensalt()).decode()


def _unauthorized(detail: str = "Invalid credentials") -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


MIN_SECRET_BYTES = 32


def _secret() -> str:
    """Return the JWT secret, failing closed (503) if it is too short to be safe."""
    secret = get_settings().jwt_secret
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise HTTPException(status_code=503, detail="Authentication is not configured")
    return secret


def hash_password(p: str) -> str:
    if len(p.encode()) > 72:
        raise ValueError("Password must be at most 72 bytes (bcrypt limit)")
    return bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()


def verify_password(p: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode(), hashed.encode())
    except (ValueError, TypeError):
        return False


def create_token() -> str:
    secret = _secret()
    now = int(time.time())
    claims = {"sub": SUBJECT, "iat": now, "exp": now + TOKEN_TTL_SECONDS}
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


class AuthError(Exception):
    """Authentication failure carrying the HTTP status and a fixed, safe message."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _check_token(token: str | None) -> str:
    """Validate a bearer token; raise AuthError (503 weak secret, 401 otherwise)."""
    secret = get_settings().jwt_secret
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise AuthError(503, "Authentication is not configured")
    if not token:
        raise AuthError(401, "Not authenticated")
    try:
        claims = jwt.decode(
            token, secret, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]}
        )
    except jwt.PyJWTError:
        raise AuthError(401, "Not authenticated") from None
    return claims["sub"]


def authenticate(authorization: str | None) -> str:
    """Validate a raw Authorization header value ('Bearer <token>')."""
    scheme, _, token = (authorization or "").partition(" ")
    return _check_token(token.strip() if scheme.lower() == "bearer" else None)


def require_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    try:
        return _check_token(creds.credentials if creds else None)
    except AuthError as exc:
        if exc.status == 503:
            raise HTTPException(status_code=503, detail=exc.detail) from None
        raise _unauthorized(exc.detail) from None


class LoginRequest(BaseModel):
    password: str


@router.post("/login")
def login(body: LoginRequest) -> dict[str, str]:
    _secret()
    stored = get_settings().admin_password_hash
    ok = verify_password(body.password, stored or _DUMMY_HASH) and bool(stored)
    if not ok:
        raise _unauthorized()
    return {"token": create_token()}


@router.get("/me")
def me(user: str = Depends(require_user)) -> dict[str, str]:
    return {"user": user}
