import re

from fastapi import FastAPI
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.projects import UPLOAD_OVERHEAD
from app.api.projects import router as projects_router
from app.auth import router as auth_router
from app.config import get_settings

_ZIP_UPLOAD_PATH = re.compile(r"^/projects/[^/]+/snapshots/zip/?$")


class UploadSizeGate:
    """Reject ZIP uploads on Content-Length alone, before multipart parsing spools the body."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and _ZIP_UPLOAD_PATH.match(scope["path"])
        ):
            raw = dict(scope["headers"]).get(b"content-length")
            status = detail = None
            if raw is None or not raw.isdigit():
                status, detail = 411, "Content-Length required"
            elif int(raw) > get_settings().max_zip_bytes + UPLOAD_OVERHEAD:
                status, detail = 413, "Archive is too large"
            if status is not None:
                await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = FastAPI(title="AI CodeGuard")
app.add_middleware(UploadSizeGate)
app.include_router(auth_router)
app.include_router(projects_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
