import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.projects import _get_project
from app.auth import require_user
from app.config import Settings, get_settings
from app.db import get_session
from app.models import Scan, Snapshot
from app.org import get_or_create_default_org
from app.scan import export, report
from app.scan.report import (
    MAX_Q, ScanDetailOut, ScanFindingOut, ScanFindingsPage, ScanListItem, ScanOut,
    SeverityFilter, SourceFilter, ToolFilter,
)
from app.scan.tools_stage import enqueue_scan

router = APIRouter(tags=["scans"], dependencies=[Depends(require_user)])

ACTIVE = ("queued", "running")


class ScanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: uuid.UUID | None = None


def _detail(session: Session, scan_id: uuid.UUID) -> ScanDetailOut:
    org = get_or_create_default_org(session)
    detail = report.scan_detail(session, org.id, scan_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    return detail


@router.post("/projects/{project_id}/scans", status_code=201, response_model=ScanOut)
def create_scan(
    project_id: uuid.UUID, body: ScanCreate | None = None,
    session: Session = Depends(get_session),
) -> Scan:
    project = _get_project(session, project_id)
    body = body or ScanCreate()
    base = select(Snapshot).where(
        Snapshot.project_id == project.id, Snapshot.organization_id == project.organization_id
    )
    # The snapshot is locked from here to the commit; the checks below write nothing, so an
    # HTTPException leaves nothing to roll back beyond the lock.
    try:
        if body.snapshot_id is not None:
            snap = session.scalars(
                base.where(Snapshot.id == body.snapshot_id).with_for_update()
            ).first()
            if snap is None:
                raise HTTPException(status_code=404, detail="Snapshot not found")
            if snap.status != "ready":
                raise HTTPException(status_code=409, detail="Snapshot is not ready")
        else:
            snap = session.scalars(
                base.where(Snapshot.status == "ready")
                .order_by(Snapshot.created_at.desc(), Snapshot.id)
                .limit(1).with_for_update()
            ).first()
            if snap is None:
                raise HTTPException(status_code=409, detail="No snapshot to scan")
        # The snapshot row lock above serialises concurrent creates for one snapshot.
        active = session.scalars(
            select(Scan.id).where(Scan.snapshot_id == snap.id, Scan.status.in_(ACTIVE)).limit(1)
        ).first()
        if active is not None:
            raise HTTPException(
                status_code=409, detail="A scan of this snapshot is already running"
            )
        scan = Scan(organization_id=project.organization_id, project_id=project.id,
                    snapshot_id=snap.id, status="queued")
        session.add(scan)
        session.flush()
        enqueue_scan(session, scan)
        session.commit()
    except HTTPException:
        raise  # nothing written; the session close releases the snapshot lock
    except BaseException:
        session.rollback()
        raise
    return scan


@router.get("/projects/{project_id}/scans", response_model=list[ScanOut])
def list_project_scans(
    project_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[ScanListItem]:
    project = _get_project(session, project_id)
    return report.scan_list(session, project.organization_id, project.id)


@router.get("/scans", response_model=list[ScanListItem])
def list_scans(session: Session = Depends(get_session)) -> list[ScanListItem]:
    org = get_or_create_default_org(session)
    return report.scan_list(session, org.id)


@router.get("/scans/{scan_id}", response_model=ScanDetailOut)
def get_scan(scan_id: uuid.UUID, session: Session = Depends(get_session)) -> ScanDetailOut:
    return _detail(session, scan_id)


def _top_limit(settings: Settings, limit: int | None) -> int:
    return min(limit if limit is not None else settings.scan_top_findings, 100)


@router.get("/scans/{scan_id}/top", response_model=list[ScanFindingOut])
def top(
    scan_id: uuid.UUID,
    limit: int | None = Query(None, ge=1, le=100),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> list[ScanFindingOut]:
    _detail_scan(session, scan_id)
    rows = report.top_findings(session, scan_id, _top_limit(settings, limit))
    return [ScanFindingOut.model_validate(r) for r in rows]


def _detail_scan(session: Session, scan_id: uuid.UUID) -> Scan:
    org = get_or_create_default_org(session)
    scan = report.get_scan(session, org.id, scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    return scan


@router.get("/scans/{scan_id}/findings", response_model=ScanFindingsPage)
def findings(
    scan_id: uuid.UUID,
    severity: SeverityFilter | None = None,
    source: SourceFilter | None = None,
    tool: ToolFilter | None = None,
    q: str | None = Query(None, max_length=MAX_Q),
    include_false_positives: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
) -> ScanFindingsPage:
    _detail_scan(session, scan_id)
    return report.findings_page(
        session, scan_id, limit=limit, offset=offset, severity=severity, source=source,
        tool=tool, q=q, include_fp=include_false_positives,
    )


@router.get("/scans/{scan_id}/export.md")
def export_markdown(
    scan_id: uuid.UUID,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    detail = _detail(session, scan_id)
    if detail.status in ("queued", "running"):
        raise HTTPException(status_code=409, detail="Scan is not finished")
    top_rows = report.top_findings(session, scan_id, _top_limit(settings, None))
    page = report.findings_page(
        session, scan_id, limit=export.MAX_RENDERED, offset=0
    )
    body = export.render_markdown(
        detail, [ScanFindingOut.model_validate(r) for r in top_rows], page.items
    )
    return Response(
        content=body,
        headers={
            "Content-Type": "text/markdown; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="codeguard-scan-{scan_id}.md"',
        },
    )
