import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse

from app.api.projects import _get_project
from app.auth import require_user
from app.config import Settings, get_settings
from app.db import get_session
from app.models import StandardRule
from app.org import get_or_create_default_org
from app.review.jobs import enqueue
from app.standards import service, suggest
from app.standards.packs import get_pack, pack_summaries
from app.standards.rules import RuleError


def _safe_loc(error: dict) -> list:
    loc = [p if isinstance(p, int) else str(p)[:64] for p in error.get("loc", ())]
    if error.get("type") == "extra_forbidden" and loc:
        loc[-1] = "<extra field>"  # the unknown key name is owner-supplied text
    return loc


class StandardsRoute(APIRoute):
    """Route class for these endpoints only: owner-supplied rule text must never be echoed.

    * ``RuleError`` (fixed message and code, never the input) becomes
      ``422 {"detail": <message>, "code": <code>}``.
    * FastAPI's default validation body includes the submitted ``input`` (and ``ctx``);
      here each error is reduced to ``loc``/``msg``/``type`` with long ``loc`` parts cut.
    """

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                errors = [
                    {
                        "loc": _safe_loc(e),
                        "msg": str(e.get("msg", ""))[:200],
                        "type": str(e.get("type", "")),
                    }
                    for e in exc.errors()
                ]
                return JSONResponse({"detail": errors}, status_code=422)
            except RuleError as exc:
                return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=422)

        return handler


router = APIRouter(
    tags=["standards"], dependencies=[Depends(require_user)], route_class=StandardsRoute
)


# Length caps run before any parsing; rules.py's own limits stay as the second line of defence.
KeyStr = Annotated[str, Field(max_length=64)]
TitleStr = Annotated[str, Field(max_length=120)]
EnumStr = Annotated[str, Field(max_length=16)]
GuidanceStr = Annotated[str, Field(max_length=1500)]
YamlStr = Annotated[str, Field(max_length=8000)]


class RuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    key: KeyStr
    title: TitleStr
    kind: EnumStr
    ecosystem: EnumStr
    severity: EnumStr
    guidance: GuidanceStr | None = None
    semgrep_yaml: YamlStr | None = None
    enabled: bool = True


class RuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TitleStr
    kind: EnumStr
    ecosystem: EnumStr
    severity: EnumStr
    guidance: GuidanceStr | None = None
    semgrep_yaml: YamlStr | None = None
    enabled: bool | None = None  # None keeps the stored value


class RulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    severity: EnumStr | None = None

    @model_validator(mode="after")
    def _one(self) -> "RulePatch":
        if self.enabled is None and self.severity is None:
            raise ValueError("enabled or severity is required")
        return self


class OverrideIn(RulePatch):
    key: KeyStr


class ValidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EnumStr
    semgrep_yaml: YamlStr | None = None
    guidance: GuidanceStr | None = None
    key: KeyStr | None = None
    title: TitleStr | None = None
    ecosystem: EnumStr | None = None
    severity: EnumStr | None = None


class RuleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID | None
    key: str
    title: str
    kind: str
    ecosystem: str
    severity: str
    guidance: str | None
    semgrep_yaml: str | None
    enabled: bool
    status: str
    origin: str
    pack: str | None
    updated_at: datetime
    scope: str | None = None


class AdoptOut(BaseModel):
    created: int
    skipped: int


class ValidateOut(BaseModel):
    ok: bool
    canonical_yaml: str | None


class RecommendationOut(BaseModel):
    pack_id: str
    ecosystem: str
    title: str
    reason: str


class SuggestOut(BaseModel):
    queued: bool
    job_id: uuid.UUID


def _now() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def _tx(session: Session) -> Iterator[None]:
    try:
        yield
        session.commit()
    except BaseException:
        session.rollback()
        raise


def _get_rule(session: Session, rule_id: uuid.UUID) -> StandardRule:
    org = get_or_create_default_org(session)
    rule = session.scalars(
        select(StandardRule).where(
            StandardRule.id == rule_id, StandardRule.organization_id == org.id
        )
    ).first()
    if rule is None:
        raise HTTPException(status_code=404, detail="rule not found")
    return rule


@router.get("/standards/packs")
def list_packs() -> list[dict]:
    return pack_summaries()


@router.post("/standards/packs/{pack_id}/adopt", response_model=AdoptOut)
def adopt(pack_id: str, session: Session = Depends(get_session)) -> AdoptOut:
    if get_pack(pack_id) is None:
        raise HTTPException(status_code=404, detail="pack not found")
    org = get_or_create_default_org(session)
    with _tx(session):
        try:
            result = service.adopt_pack(session, org.id, pack_id, now=_now())
        except service.AdoptConflict:
            raise HTTPException(status_code=409, detail="adopt in progress") from None
    return AdoptOut(created=result.created, skipped=result.skipped)


@router.post("/standards/validate", response_model=ValidateOut)
def validate(body: ValidateIn) -> ValidateOut:
    _, canonical = service.validate_fields(
        key=body.key or "validate-only",
        title=body.title or "validate",
        kind=body.kind,
        ecosystem=body.ecosystem or "python",
        severity=body.severity or "medium",
        guidance=body.guidance,
        semgrep_yaml=body.semgrep_yaml,
    )
    return ValidateOut(ok=True, canonical_yaml=canonical)


@router.get("/standards", response_model=list[RuleOut])
def list_rules(
    project_id: uuid.UUID | None = None,
    include: Literal["all", "effective"] = "all",
    status: Literal["active", "suggested", "rejected"] | None = None,
    kind: Literal["executable", "guidance"] | None = None,
    session: Session = Depends(get_session),
) -> list[RuleOut]:
    org = get_or_create_default_org(session)
    if include == "effective":
        if project_id is None:
            raise HTTPException(status_code=422, detail="project_id is required for effective")
        project = _get_project(session, project_id)
        if status not in (None, "active"):
            return []
        pairs = service.resolve_effective(
            session, project, kinds=[kind] if kind is not None else None
        )
        out = []
        for rule, scope in pairs:
            item = RuleOut.model_validate(rule)
            item.scope = scope
            out.append(item)
        return out
    if project_id is not None:
        project = _get_project(session, project_id)
        scope_filter = StandardRule.project_id == project.id
    else:
        scope_filter = StandardRule.project_id.is_(None)
    stmt = select(StandardRule).where(StandardRule.organization_id == org.id, scope_filter)
    if status is not None:
        stmt = stmt.where(StandardRule.status == status)
    if kind is not None:
        stmt = stmt.where(StandardRule.kind == kind)
    rows = session.scalars(stmt.order_by(StandardRule.ecosystem, StandardRule.key))
    return [RuleOut.model_validate(r) for r in rows]


@router.post("/standards", status_code=201, response_model=RuleOut)
def create_rule(body: RuleIn, session: Session = Depends(get_session)) -> StandardRule:
    org = get_or_create_default_org(session)
    if body.project_id is not None:
        _get_project(session, body.project_id)
    with _tx(session):
        try:
            row = service.create_rule(
                session,
                org.id,
                body.project_id,
                key=body.key,
                title=body.title,
                kind=body.kind,
                ecosystem=body.ecosystem,
                severity=body.severity,
                guidance=body.guidance,
                semgrep_yaml=body.semgrep_yaml,
                enabled=body.enabled,
                now=_now(),
            )
        except service.KeyExists:
            raise HTTPException(status_code=409, detail="key exists") from None
    return row


@router.put("/standards/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: uuid.UUID, body: RuleUpdate, session: Session = Depends(get_session)
) -> StandardRule:
    row = _get_rule(session, rule_id)
    with _tx(session):
        service.update_rule(
            session,
            row,
            title=body.title,
            kind=body.kind,
            ecosystem=body.ecosystem,
            severity=body.severity,
            guidance=body.guidance,
            semgrep_yaml=body.semgrep_yaml,
            enabled=body.enabled,
            now=_now(),
        )
    return row


@router.patch("/standards/{rule_id}", response_model=RuleOut)
def patch_rule(
    rule_id: uuid.UUID, body: RulePatch, session: Session = Depends(get_session)
) -> StandardRule:
    row = _get_rule(session, rule_id)
    with _tx(session):
        service.patch_rule(session, row, enabled=body.enabled, severity=body.severity, now=_now())
    return row


@router.delete("/standards/{rule_id}", status_code=204)
def delete_rule(rule_id: uuid.UUID, session: Session = Depends(get_session)) -> Response:
    row = _get_rule(session, rule_id)
    with _tx(session):
        session.delete(row)
    return Response(status_code=204)


def _decide(rule_id: uuid.UUID, session: Session, accept: bool) -> StandardRule:
    row = _get_rule(session, rule_id)
    with _tx(session):
        try:
            service.set_suggestion_status(session, row, accept=accept, now=_now())
        except service.NotASuggestion:
            raise HTTPException(status_code=409, detail="not a suggestion") from None
        except service.OrgKeyActive:
            raise HTTPException(status_code=409, detail="key exists at org level") from None
    return row


@router.post("/standards/{rule_id}/accept", response_model=RuleOut)
def accept_rule(rule_id: uuid.UUID, session: Session = Depends(get_session)) -> StandardRule:
    return _decide(rule_id, session, True)


@router.post("/standards/{rule_id}/reject", response_model=RuleOut)
def reject_rule(rule_id: uuid.UUID, session: Session = Depends(get_session)) -> StandardRule:
    return _decide(rule_id, session, False)


@router.post("/projects/{project_id}/standards/override", response_model=RuleOut)
def override_rule(
    project_id: uuid.UUID, body: OverrideIn, session: Session = Depends(get_session)
) -> StandardRule:
    project = _get_project(session, project_id)
    not_active = False
    row = None
    with _tx(session):
        try:
            row = service.override_rule(
                session,
                project,
                key=body.key,
                enabled=body.enabled,
                severity=body.severity,
                now=_now(),
            )
        except service.KeyExists:
            raise HTTPException(status_code=409, detail="key exists") from None
        except service.NotActive:
            not_active = True  # nothing was written; answered after the transaction closes
    if not_active:
        raise HTTPException(status_code=409, detail="rule is not active")
    if row is None:
        raise HTTPException(status_code=404, detail="rule not found")
    return row


@router.get(
    "/projects/{project_id}/standards/recommendations", response_model=list[RecommendationOut]
)
def recommendations(
    project_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[RecommendationOut]:
    """Starter packs for the ecosystems of the project's latest snapshot that the
    organisation has not adopted yet. Deterministic; no model is called."""
    project = _get_project(session, project_id)
    return [
        RecommendationOut(pack_id=r.pack_id, ecosystem=r.ecosystem, title=r.title,
                          reason=r.reason)
        for r in suggest.recommend_packs(session, project)
    ]


def suggest_dedupe_key(project_id: uuid.UUID) -> str:
    # One active suggestion job per project.
    return f"suggest:{project_id}"


@router.post(
    "/projects/{project_id}/standards/suggest", status_code=202, response_model=SuggestOut
)
def queue_suggestions(
    project_id: uuid.UUID,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> SuggestOut:
    """Queue the opt-in AI suggestion job (``suggest_standards``). Sends nothing itself.

    404 "Project not found"; 409, checked in this order: "privacy mode" (the project is not
    ``full_ai``), "not enabled" (no ``ai_provider`` or standards off), "no snapshot" (no
    ready snapshot), "no source files" (no default-branch import snapshot: only pull request
    snapshots), "too many pending suggestions" (``MAX_RULES`` already wait for the owner),
    "suggestion in progress" (a job for this project is queued or running).
    The job re-checks every gate when it runs."""
    project = _get_project(session, project_id)
    if project.privacy_mode != "full_ai":
        raise HTTPException(status_code=409, detail="privacy mode")
    if not (settings.ai_provider or "").strip() or not settings.standards_enabled:
        raise HTTPException(status_code=409, detail="not enabled")
    if suggest.latest_snapshot(session, project) is None:
        raise HTTPException(status_code=409, detail="no snapshot")
    if suggest.latest_import_snapshot(session, project) is None:
        raise HTTPException(status_code=409, detail="no source files")
    if suggest.pending_suggestions(session, project) >= suggest.MAX_RULES:
        raise HTTPException(status_code=409, detail="too many pending suggestions")
    with _tx(session):
        job = enqueue(
            session, "suggest_standards", suggest_dedupe_key(project.id),
            {"project_id": str(project.id)},
        )
        if job is None:
            raise HTTPException(status_code=409, detail="suggestion in progress")
    return SuggestOut(queued=True, job_id=job.id)
