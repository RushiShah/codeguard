import re

from fastapi import FastAPI, HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.inbox import router as inbox_router
from app.api.projects import UPLOAD_OVERHEAD
from app.api.projects import router as projects_router
from app.api.pulls import router as pulls_router
from app.api.scans import router as scans_router
from app.api.standards import router as standards_router
from app.auth import AuthError, authenticate
from app.auth import router as auth_router
from app.config import Settings, get_settings

# Mirrors the router's `/projects/{project_id}/snapshots/zip` (any single non-empty segment, since
# the handler's UUID parsing is stricter than the router), plus the redirect_slashes variant.
# Deferred: a non-empty ASGI root_path (mounting under a prefix) is not handled.
_ZIP_UPLOAD_PATH = re.compile(r"^/projects/[^/]+/snapshots/zip/?$")
_TOO_LARGE = "Archive is too large"


class UploadSizeGate:
    """Guard the ZIP upload route before any request body is read or spooled.

    Order: authenticate (401/503), then 411 for a missing Content-Length or any
    Transfer-Encoding, then 413 for an oversize declared length. While the body streams,
    the bytes actually received are counted and the request is aborted with 413 if they
    exceed the declared length or the hard cap, whatever the framing.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _ZIP_UPLOAD_PATH.match(scope["path"]):
            await self.app(scope, receive, send)
            return

        headers = {k: v for k, v in scope["headers"]}
        try:
            authenticate(headers.get(b"authorization", b"").decode("latin-1"))
        except AuthError as exc:
            extra = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
            await self._reject(scope, receive, send, exc.status, exc.detail, extra)
            return

        cap = get_settings().max_zip_bytes + UPLOAD_OVERHEAD
        raw = headers.get(b"content-length")
        if b"transfer-encoding" in headers or raw is None or not raw.isdigit():
            await self._reject(scope, receive, send, 411, "Content-Length required")
            return
        declared = int(raw)
        if declared > cap:
            await self._reject(scope, receive, send, 413, _TOO_LARGE)
            return

        limit = min(declared, cap)
        seen = 0

        async def counting_receive() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # HTTPException passes through Starlette's multipart error wrapping
                    raise HTTPException(status_code=413, detail=_TOO_LARGE)
            return message

        await self.app(scope, counting_receive, send)

    @staticmethod
    async def _reject(
        scope: Scope,
        receive: Receive,
        send: Send,
        status: int,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        await JSONResponse({"detail": detail}, status_code=status, headers=headers)(
            scope, receive, send
        )


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(
        title="AI CodeGuard",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
    )
    app.add_middleware(UploadSizeGate)
    # Added last so it is the OUTERMOST middleware: the Host check runs before the upload
    # gate can authenticate or read anything.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    app.include_router(auth_router)
    app.include_router(projects_router)
    app.include_router(pulls_router)
    app.include_router(standards_router)
    app.include_router(inbox_router)
    app.include_router(scans_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app(get_settings())
