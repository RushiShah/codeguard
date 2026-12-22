"""Read side of a whole-codebase scan: response models and the queries behind them.

Everything here is org-scoped by the caller passing the organization id, and nothing is
written. Counts are computed at read time from the stored findings; findings the AI triaged
as ``likely_false_positive`` are left out of counts, the top list and (by default) the
findings list, and are reported separately.
"""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.models import Project, Scan, ScanFinding, ScanToolRun, Snapshot
from app.review.tools.normalize import SEVERITIES
from app.review.tools.runner import BUILTIN_ADAPTERS

FALSE_POSITIVE = "likely_false_positive"
CONFIDENCES = ("high", "medium", "low")
SOURCES = ("tool_confirmed", "ai_suspected")
SeverityFilter = Literal[SEVERITIES]  # type: ignore[valid-type]
SourceFilter = Literal[SOURCES]  # type: ignore[valid-type]
ToolFilter = Literal[(*BUILTIN_ADAPTERS, "ai")]  # type: ignore[valid-type]
MAX_Q = 200
LIST_CAP = 100

_SEVERITY_RANK = case(
    {s: i for i, s in enumerate(SEVERITIES)}, value=ScanFinding.severity, else_=len(SEVERITIES)
)
_CONFIDENCE_RANK = case(
    {s: i for i, s in enumerate(CONFIDENCES)}, value=ScanFinding.confidence,
    else_=len(CONFIDENCES),
)
_SOURCE_RANK = case({"tool_confirmed": 0}, value=ScanFinding.source, else_=1)
FINDING_ORDER = (
    _SEVERITY_RANK, _CONFIDENCE_RANK, _SOURCE_RANK, ScanFinding.hotspot_rank.asc().nulls_last(),
    ScanFinding.path, ScanFinding.start_line, ScanFinding.id,
)
_NOT_FP = or_(ScanFinding.triage.is_(None), ScanFinding.triage != FALSE_POSITIVE)


class ScanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    snapshot_id: uuid.UUID
    status: str
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    ai_status: str
    ai_error: str | None
    ai_model: str | None
    ai_summary: str | None  # AI-written, untrusted text
    input_tokens: int
    output_tokens: int


class ScanListItem(ScanOut):
    project_name: str
    snapshot_ref: str
    findings_total: int
    severity_counts: dict[str, int]


class ToolRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tool: str
    status: str
    duration_ms: int
    findings_total: int
    findings_stored: int
    error: str | None


class HotspotOut(BaseModel):
    path: str
    score: float
    reasons: list[str]


class Counts(BaseModel):
    by_severity: dict[str, int]
    by_source: dict[str, int]
    by_tool: dict[str, int]


class ScanDetailOut(ScanOut):
    project_name: str
    privacy_mode: str
    snapshot_ref: str
    stack: dict
    gaps: list
    tool_runs: list[ToolRunOut]
    counts: Counts
    likely_false_positive: int
    hotspots: list[HotspotOut]


class ScanFindingOut(BaseModel):
    """AI text (title, description, why, suggested_fix, triage_note of ``ai_suspected`` rows
    and every triage note) is untrusted: escape it when displaying."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tool: str
    rule_id: str
    severity: str
    confidence: str
    source: str
    title: str
    description: str
    path: str
    start_line: int
    end_line: int
    snippet: str
    why: str
    suggested_fix: str | None
    triage: str | None
    triage_note: str | None
    hotspot_rank: int | None


class ScanFindingsPage(BaseModel):
    items: list[ScanFindingOut]
    total: int


def get_scan(session: Session, org_id: uuid.UUID, scan_id: uuid.UUID) -> Scan | None:
    return session.scalars(
        select(Scan).where(Scan.id == scan_id, Scan.organization_id == org_id)
    ).first()


def _hotspots(stats: dict) -> list[HotspotOut]:
    out = []
    for h in (stats or {}).get("hotspots") or []:
        try:
            out.append(HotspotOut(path=h["path"], score=h["score"], reasons=list(h["reasons"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def scan_detail(session: Session, org_id: uuid.UUID, scan_id: uuid.UUID) -> ScanDetailOut | None:
    row = session.execute(
        select(Scan, Project, Snapshot)
        .join(Project, Project.id == Scan.project_id)
        .join(Snapshot, Snapshot.id == Scan.snapshot_id)
        .where(
            Scan.id == scan_id, Scan.organization_id == org_id,
            Project.organization_id == org_id, Snapshot.organization_id == org_id,
        )
    ).first()
    if row is None:
        return None
    scan, project, snapshot = row
    runs = session.scalars(
        select(ScanToolRun).where(ScanToolRun.scan_id == scan.id).order_by(ScanToolRun.tool)
    ).all()
    sev = {s: 0 for s in SEVERITIES}
    src: dict[str, int] = {s: 0 for s in SOURCES}
    tools: dict[str, int] = {}
    fp = 0
    for severity, source, tool, triage, n in session.execute(
        select(
            ScanFinding.severity, ScanFinding.source, ScanFinding.tool, ScanFinding.triage,
            func.count(),
        )
        .where(ScanFinding.scan_id == scan.id)
        .group_by(ScanFinding.severity, ScanFinding.source, ScanFinding.tool, ScanFinding.triage)
    ):
        if triage == FALSE_POSITIVE:
            fp += n
            continue
        sev[severity] = sev.get(severity, 0) + n
        src[source] = src.get(source, 0) + n
        tools[tool] = tools.get(tool, 0) + n
    base = ScanOut.model_validate(scan).model_dump()
    return ScanDetailOut(
        **base,
        project_name=project.name,
        privacy_mode=project.privacy_mode,
        snapshot_ref=snapshot.source_ref,
        stack=snapshot.stack or {},
        gaps=list(scan.gaps or []),
        tool_runs=[ToolRunOut.model_validate(r) for r in runs],
        counts=Counts(by_severity=sev, by_source=src, by_tool=tools),
        likely_false_positive=fp,
        hotspots=_hotspots(scan.stats),
    )


def scan_list(
    session: Session, org_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> list[ScanListItem]:
    """Newest scans with project name, snapshot ref and non-false-positive counts: two
    queries however many scans there are."""
    q = (
        select(Scan, Project.name, Snapshot.source_ref)
        .join(Project, Project.id == Scan.project_id)
        .join(Snapshot, Snapshot.id == Scan.snapshot_id)
        .where(
            Scan.organization_id == org_id, Project.organization_id == org_id,
            Snapshot.organization_id == org_id,
        )
        .order_by(Scan.created_at.desc(), Scan.id)
        .limit(LIST_CAP)
    )
    if project_id is not None:
        q = q.where(Scan.project_id == project_id)
    rows = session.execute(q).all()
    counts: dict[uuid.UUID, dict[str, int]] = {}
    if rows:
        for sid, severity, n in session.execute(
            select(ScanFinding.scan_id, ScanFinding.severity, func.count())
            .where(ScanFinding.scan_id.in_([r[0].id for r in rows]), _NOT_FP)
            .group_by(ScanFinding.scan_id, ScanFinding.severity)
        ):
            counts.setdefault(sid, {})[severity] = n
    items = []
    for scan, name, ref in rows:
        sev = {s: 0 for s in SEVERITIES} | counts.get(scan.id, {})
        items.append(ScanListItem(
            **ScanOut.model_validate(scan).model_dump(), project_name=name, snapshot_ref=ref,
            findings_total=sum(sev.values()), severity_counts=sev,
        ))
    return items


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filtered(
    scan_id: uuid.UUID, *, severity=None, source=None, tool=None, q=None, include_fp=False
):
    stmt = select(ScanFinding).where(ScanFinding.scan_id == scan_id)
    if not include_fp:
        stmt = stmt.where(_NOT_FP)
    if severity:
        stmt = stmt.where(ScanFinding.severity == severity)
    if source:
        stmt = stmt.where(ScanFinding.source == source)
    if tool:
        stmt = stmt.where(ScanFinding.tool == tool)
    if q:
        stmt = stmt.where(ScanFinding.path.ilike(f"%{_escape_like(q)}%", escape="\\"))
    return stmt


def top_findings(session: Session, scan_id: uuid.UUID, limit: int) -> list[ScanFinding]:
    return list(session.scalars(_filtered(scan_id).order_by(*FINDING_ORDER).limit(limit)))


def findings_page(
    session: Session, scan_id: uuid.UUID, *, limit: int, offset: int, **filters
) -> ScanFindingsPage:
    stmt = _filtered(scan_id, **filters)
    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = session.scalars(stmt.order_by(*FINDING_ORDER).limit(limit).offset(offset)).all()
    return ScanFindingsPage(
        items=[ScanFindingOut.model_validate(r) for r in rows], total=total
    )
