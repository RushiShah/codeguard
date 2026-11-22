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


def require_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    secret = _secret()
    if creds is None:
        raise _unauthorized("Not authenticated")
    try:
        claims = jwt.decode(
            creds.credentials,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWTError:
        raise _unauthorized("Not authenticated") from None
    return claims["sub"]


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
