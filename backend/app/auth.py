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


def hash_password(p: str) -> str:
    return bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()


def verify_password(p: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode(), hashed.encode())
    except (ValueError, TypeError):
        return False


def create_token() -> str:
    now = int(time.time())
    claims = {"sub": SUBJECT, "iat": now, "exp": now + TOKEN_TTL_SECONDS}
    return jwt.encode(claims, get_settings().jwt_secret, algorithm=ALGORITHM)


def require_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> str:
    if creds is None:
        raise _unauthorized("Not authenticated")
    try:
        claims = jwt.decode(
            creds.credentials,
            get_settings().jwt_secret,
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
    stored = get_settings().admin_password_hash
    ok = verify_password(body.password, stored or _DUMMY_HASH) and bool(stored)
    if not ok:
        raise _unauthorized()
    return {"token": create_token()}


@router.get("/me")
def me(user: str = Depends(require_user)) -> dict[str, str]:
    return {"user": user}
