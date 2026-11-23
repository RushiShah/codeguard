import hashlib
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_user
from app.config import Settings, get_settings
from app.db import get_session
from app.ingestion.builder import build_snapshot
from app.ingestion.errors import (
    IngestError,
    InvalidArchive,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
)
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
    fetch_repo,
)
from app.ingestion.store import LocalSnapshotStore, SnapshotStore
from app.ingestion.types import RawFile
from app.ingestion.zip_source import read_zip
from app.models import Project, Snapshot
from app.org import get_or_create_default_org

router = APIRouter(tags=["projects"], dependencies=[Depends(require_user)])

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_CHUNK = 1024 * 1024
UPLOAD_OVERHEAD = 1024 * 1024  # multipart framing allowance on top of max_zip_bytes

GitHubFetcher = Callable[[str, str | None, str], FetchResult]

_ERROR_MAP: list[tuple[type[IngestError], int, str]] = [
    (UnsafeArchive, 422, "Archive contains unsafe entries"),
    (InvalidArchive, 422, "Invalid or unsupported archive"),
    (ZipTooLarge, 413, "Archive is too large"),
    (ZipTooManyEntries, 413, "Archive contains too many entries"),
    (GitHubNotFound, 404, "GitHub repository or ref not found"),
    (GitHubAuthError, 502, "GitHub rejected the configured credentials"),
    (GitHubRateLimited, 429, "GitHub rate limit reached"),
    (GitHubUnavailable, 502, "GitHub is unavailable"),
]


def _http_error(exc: IngestError) -> HTTPException:
    for cls, status, message in _ERROR_MAP:
        if isinstance(exc, cls):
            return HTTPException(status_code=status, detail=message)
    return HTTPException(status_code=422, detail="Invalid source")


def get_store(settings: Settings = Depends(get_settings)) -> SnapshotStore:
    return LocalSnapshotStore(Path(settings.snapshot_dir))


def get_github_fetcher() -> GitHubFetcher:
    return fetch_repo


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    source_type: Literal["github", "zip"]
    github_repo: str | None = None
    privacy_mode: Literal["full_ai", "tools_only"] = "full_ai"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not 0 < len(v) <= 255:
            raise ValueError("name must be 1-255 characters")
        return v

    @model_validator(mode="after")
    def _check_repo(self) -> "ProjectCreate":
        if self.source_type == "github":
            repo = self.github_repo
            if (
                not repo
                or len(repo) > 255
                or not _REPO_RE.fullmatch(repo)
                or any(p in (".", "..") for p in repo.split("/"))
            ):
                raise ValueError("github projects require github_repo as owner/name")
        elif self.github_repo is not None:
            raise ValueError("zip projects must not have github_repo")
        return self


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    source_type: str
    github_repo: str | None
    privacy_mode: str
    review_enabled: bool
    created_at: datetime


class SnapshotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    source_ref: str
    status: str
    stack: dict
    file_count: int
    total_bytes: int
    created_at: datetime


class GitHubSnapshotIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str | None = None

    @field_validator("ref")
    @classmethod
    def _ref(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if (
            not 0 < len(v) <= 255
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in v)
            or ".." in v
            or v.startswith("-")
        ):
            raise ValueError("invalid ref")
        return v


def _get_project(session: Session, project_id: uuid.UUID) -> Project:
    org = get_or_create_default_org(session)
    project = session.scalars(
        select(Project).where(Project.id == project_id, Project.organization_id == org.id)
    ).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.post("/projects", status_code=201, response_model=ProjectOut)
def create_project(body: ProjectCreate, session: Session = Depends(get_session)) -> Project:
    try:
        org = get_or_create_default_org(session)
        project = Project(
            organization_id=org.id,
            name=body.name,
            source_type=body.source_type,
            github_repo=body.github_repo,
            privacy_mode=body.privacy_mode,
        )
        session.add(project)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return project


@router.get("/projects", response_model=list[ProjectOut])
def list_projects(session: Session = Depends(get_session)) -> list[Project]:
    org = get_or_create_default_org(session)
    return list(
        session.scalars(
            select(Project)
            .where(Project.organization_id == org.id)
            .order_by(Project.created_at.desc(), Project.id)
        )
    )


@router.get("/projects/{project_id}", response_model=ProjectOut)
def get_project(project_id: uuid.UUID, session: Session = Depends(get_session)) -> Project:
    return _get_project(session, project_id)


def _read_capped(file: UploadFile, limit: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = file.file.read(_CHUNK)
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail="Archive is too large")


log = logging.getLogger(__name__)


@contextmanager
def _ingest_errors() -> Iterator[None]:
    """Map every failure on the ingestion path to a fixed-message HTTP error."""
    try:
        yield
    except HTTPException:
        raise
    except IngestError as exc:
        raise _http_error(exc) from None
    except ValueError:  # e.g. the builder's duplicate-path check
        raise HTTPException(status_code=422, detail="Invalid archive contents") from None
    except Exception:
        log.exception("unexpected ingestion failure")
        raise HTTPException(status_code=500, detail="Internal error") from None


def _persist(
    session: Session,
    store: SnapshotStore,
    project: Project,
    source_ref: str,
    files: list[RawFile],
    skipped: list[dict] | None = None,
) -> Snapshot:
    snapshot_id = None
    try:
        snapshot = build_snapshot(session, store, project, source_ref, files, skipped=skipped)
        snapshot_id = snapshot.id
        session.commit()
    except BaseException:
        session.rollback()
        if snapshot_id is not None:  # builder succeeded, so its files exist; commit failed
            try:
                store.delete_snapshot(snapshot_id)
            except Exception:
                log.warning("cleanup after failed commit failed for %s", snapshot_id, exc_info=True)
        raise
    return snapshot


@router.post("/projects/{project_id}/snapshots/zip", status_code=201, response_model=SnapshotOut)
def upload_zip(
    project_id: uuid.UUID,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    store: SnapshotStore = Depends(get_store),
    settings: Settings = Depends(get_settings),
) -> Snapshot:
    project = _get_project(session, project_id)
    if project.source_type != "zip":
        raise HTTPException(status_code=409, detail="Project source_type is not zip")
    data = _read_capped(file, settings.max_zip_bytes)  # deferred: bytes(buf) copy doubles peak memory
    with _ingest_errors():
        files = read_zip(data, settings.max_zip_bytes, settings.max_zip_entries)
        source_ref = "zip:" + hashlib.sha256(data).hexdigest()[:12]
        return _persist(session, store, project, source_ref, files)


@router.post(
    "/projects/{project_id}/snapshots/github", status_code=201, response_model=SnapshotOut
)
def snapshot_from_github(
    project_id: uuid.UUID,
    body: GitHubSnapshotIn | None = None,
    session: Session = Depends(get_session),
    store: SnapshotStore = Depends(get_store),
    settings: Settings = Depends(get_settings),
    fetcher: GitHubFetcher = Depends(get_github_fetcher),
) -> Snapshot:
    project = _get_project(session, project_id)
    if project.source_type != "github" or not project.github_repo:
        raise HTTPException(status_code=409, detail="Project source_type is not github")
    token = settings.github_token
    if not token:
        raise HTTPException(status_code=503, detail="GitHub is not configured")
    ref = body.ref if body else None
    with _ingest_errors():
        try:
            # deferred: the fetch runs inside the open DB transaction (holds a connection)
            result = fetcher(project.github_repo, ref, token)
        except ValueError:
            # fetch_repo rejects a malformed token (ref/repo were validated earlier).
            raise HTTPException(status_code=503, detail="GitHub is not configured") from None
        return _persist(
            session, store, project, result.commit_sha, result.files, skipped=result.skipped
        )


@router.get("/projects/{project_id}/snapshots", response_model=list[SnapshotOut])
def list_snapshots(project_id: uuid.UUID, session: Session = Depends(get_session)) -> list[Snapshot]:
    project = _get_project(session, project_id)
    return list(
        session.scalars(
            select(Snapshot)
            .where(
                Snapshot.project_id == project.id,
                Snapshot.organization_id == project.organization_id,
            )
            .order_by(Snapshot.created_at.desc(), Snapshot.id)
        )
    )


@router.get("/snapshots/{snapshot_id}", response_model=SnapshotOut)
def get_snapshot(snapshot_id: uuid.UUID, session: Session = Depends(get_session)) -> Snapshot:
    org = get_or_create_default_org(session)
    snap = session.scalars(
        select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.organization_id == org.id)
    ).first()
    if snap is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return snap
