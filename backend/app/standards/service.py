"""Standards service: effective rule resolution, pack adoption and rule writes.

Callers own the transaction (commit / rollback); every function here only flushes.
Unique-index races are resolved by the partial unique indexes: an ``IntegrityError`` on
one of them (matched by constraint name, never by message text) becomes ``KeyExists``.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Project, PullRequestRevision, Snapshot, StandardRule
from app.standards.packs import get_pack
from app.standards.rules import (
    RuleError,
    ValidatedRule,
    build_semgrep_yaml,
    validate_rendered,
    validate_rule_fields,
    validate_severity,
)

if TYPE_CHECKING:
    from app.config import Settings

log = logging.getLogger(__name__)

KEY_INDEXES = frozenset({"uq_standard_rules_org_key", "uq_standard_rules_project_key"})


class KeyExists(Exception):
    """A rule with this key already exists at the same level."""


class NotActive(Exception):
    """An override targets a project row that is not active (suggested or rejected)."""


class AdoptConflict(Exception):
    """A concurrent adoption keeps winning the unique index; the caller may retry later."""


class NotASuggestion(Exception):
    """Accept/reject on a rule whose status is not ``suggested``."""


class OrgKeyActive(Exception):
    """Accepting a project suggestion whose key is an active organisation rule: the
    suggestion would silently replace that rule for the project."""


@dataclass(frozen=True)
class AdoptResult:
    created: int
    skipped: int


# ---------------------------------------------------------------- validation


def validate_fields(
    *,
    key: str,
    title: str,
    kind: str,
    ecosystem: str,
    severity: str,
    guidance: str | None,
    semgrep_yaml: str | None,
) -> tuple[ValidatedRule, str | None]:
    """Validate and, for executable rules, also render the canonical YAML (raises RuleError)."""
    rule = validate_rule_fields(
        key=key,
        title=title,
        kind=kind,
        ecosystem=ecosystem,
        severity=severity,
        guidance=guidance,
        semgrep_yaml=semgrep_yaml,
    )
    canonical = build_semgrep_yaml(rule) if rule.kind == "executable" else None
    return rule, canonical


def _apply(row: StandardRule, rule: ValidatedRule, semgrep_yaml: str | None) -> None:
    row.title = rule.title
    row.kind = rule.kind
    row.ecosystem = rule.ecosystem
    row.severity = rule.severity
    row.guidance = rule.guidance
    row.semgrep_yaml = semgrep_yaml if rule.kind == "executable" else None


def _is_key_violation(exc: IntegrityError) -> bool:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None) in KEY_INDEXES


# ---------------------------------------------------------------- effective rules


def latest_import_snapshot(session: Session, project: Project) -> Snapshot | None:
    """The latest ready snapshot that no pull request revision points at: a default-branch
    import, never a PR head (which can carry unreviewed contributor content)."""
    return session.scalars(
        select(Snapshot)
        .where(
            Snapshot.project_id == project.id,
            Snapshot.organization_id == project.organization_id,
            Snapshot.status == "ready",
            ~select(PullRequestRevision.id)
            .where(PullRequestRevision.snapshot_id == Snapshot.id)
            .exists(),
        )
        .order_by(Snapshot.created_at.desc(), Snapshot.id)
        .limit(1)
    ).first()


def detected_ecosystems(
    session: Session, project: Project, *, snapshot_id: uuid.UUID | None = None
) -> set[str] | None:
    """Ecosystems of one snapshot's stack, or None when unknown/empty (no filter).

    With ``snapshot_id`` (the PR head under review) that snapshot of this project is used;
    without it, the trusted default-branch import snapshot (``latest_import_snapshot``),
    never a PR head. One query either way.

    A snapshot whose ecosystems are all unknown to the rules (for example ``["go"]``) is
    NOT treated as empty: it filters out every rule, because no rule ecosystem matches.
    """
    if snapshot_id is not None:
        snap = session.scalars(
            select(Snapshot).where(
                Snapshot.id == snapshot_id,
                Snapshot.project_id == project.id,
                Snapshot.organization_id == project.organization_id,
            )
        ).first()
    else:
        snap = latest_import_snapshot(session, project)
    if snap is None or not isinstance(snap.stack, dict):
        return None
    eco = snap.stack.get("ecosystems")
    if not isinstance(eco, list):
        return None
    found = {e for e in eco if isinstance(e, str)}
    return found or None


def resolve_effective(
    session: Session,
    project: Project,
    *,
    kinds: Collection[str] | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> list[tuple[StandardRule, str]]:
    """(rule, scope) pairs, scope ``org`` or ``project``; two queries, resolved in Python.

    The ecosystem filter uses ``snapshot_id``'s stack when given (a review passes the PR
    head it reviews), else the default-branch import snapshot (``detected_ecosystems``)."""
    rows = session.scalars(
        select(StandardRule).where(
            StandardRule.organization_id == project.organization_id,
            or_(StandardRule.project_id.is_(None), StandardRule.project_id == project.id),
        )
    ).all()
    merged: dict[str, tuple[StandardRule, str]] = {}
    for r in rows:
        if r.project_id is None:
            merged[r.key] = (r, "org")
    for r in rows:
        # An override wins even when disabled, but a pending (suggested) or rejected
        # project row never shadows the organisation rule.
        if r.project_id is not None and r.status == "active":
            merged[r.key] = (r, "project")

    ecosystems = detected_ecosystems(session, project, snapshot_id=snapshot_id)
    out = []
    for rule, scope in merged.values():
        if rule.status != "active" or not rule.enabled:
            continue
        if kinds is not None and rule.kind not in kinds:
            continue
        if ecosystems is not None and rule.ecosystem not in ecosystems:
            continue
        out.append((rule, scope))
    out.sort(key=lambda p: (p[0].ecosystem, p[0].key))
    return out


def effective_rules(
    session: Session,
    project: Project,
    *,
    kinds: Collection[str] | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> list[StandardRule]:
    return [
        r for r, _ in resolve_effective(session, project, kinds=kinds, snapshot_id=snapshot_id)
    ]


# ---------------------------------------------------------------- packs


def _org_keys(session: Session, organization_id: uuid.UUID) -> set[str]:
    return set(
        session.scalars(
            select(StandardRule.key).where(
                StandardRule.organization_id == organization_id,
                StandardRule.project_id.is_(None),
            )
        )
    )


def _adopt_once(
    session: Session, organization_id: uuid.UUID, pack, existing: set[str], now: datetime
) -> AdoptResult:
    existing = set(existing)
    created = skipped = 0
    with session.begin_nested():
        for pr in pack.rules:
            if pr.key in existing:
                skipped += 1
                continue
            rule = validate_rule_fields(
                key=pr.key,
                title=pr.title,
                kind=pr.kind,
                ecosystem=pack.ecosystem,
                severity=pr.severity,
                guidance=pr.guidance,
                semgrep_yaml=pr.semgrep_yaml,
            )
            row = StandardRule(
                organization_id=organization_id,
                project_id=None,
                key=rule.key,
                origin="starter",
                pack=pack.id,
                status="active",
                enabled=True,
                updated_at=now,
            )
            _apply(row, rule, pr.semgrep_yaml)
            session.add(row)
            existing.add(rule.key)
            created += 1
    return AdoptResult(created, skipped)


def adopt_pack(
    session: Session, organization_id: uuid.UUID, pack_id: str, *, now: datetime
) -> AdoptResult:
    """Copy a pack into the organisation level, skipping keys already there.

    Atomic (one savepoint per attempt). If a concurrent adoption wins the unique index, the
    keys are re-read and the adoption retried once; a second conflict raises ``AdoptConflict``.
    """
    pack = get_pack(pack_id)
    if pack is None:
        raise KeyError(pack_id)
    existing = _org_keys(session, organization_id)
    try:
        return _adopt_once(session, organization_id, pack, existing, now)
    except IntegrityError as exc:
        if not _is_key_violation(exc):
            raise
    existing = _org_keys(session, organization_id)
    try:
        return _adopt_once(session, organization_id, pack, existing, now)
    except IntegrityError as exc:
        if not _is_key_violation(exc):
            raise
        raise AdoptConflict() from None


# ---------------------------------------------------------------- writes


def create_rule(
    session: Session,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    *,
    key: str,
    title: str,
    kind: str,
    ecosystem: str,
    severity: str,
    guidance: str | None,
    semgrep_yaml: str | None,
    enabled: bool,
    now: datetime,
) -> StandardRule:
    rule, _ = validate_fields(
        key=key,
        title=title,
        kind=kind,
        ecosystem=ecosystem,
        severity=severity,
        guidance=guidance,
        semgrep_yaml=semgrep_yaml,
    )
    row = StandardRule(
        organization_id=organization_id,
        project_id=project_id,
        key=rule.key,
        origin="custom",
        status="active",
        enabled=enabled,
        updated_at=now,
    )
    _apply(row, rule, semgrep_yaml)
    try:
        with session.begin_nested():
            session.add(row)
    except IntegrityError as exc:
        if _is_key_violation(exc):
            raise KeyExists() from None
        raise
    return row


def update_rule(
    session: Session,
    row: StandardRule,
    *,
    title: str,
    kind: str,
    ecosystem: str,
    severity: str,
    guidance: str | None,
    semgrep_yaml: str | None,
    enabled: bool | None,
    now: datetime,
) -> StandardRule:
    """Replace the editable fields; status is unchanged (a suggestion stays a suggestion).

    ``enabled=None`` keeps the stored value.
    """
    rule, _ = validate_fields(
        key=row.key,
        title=title,
        kind=kind,
        ecosystem=ecosystem,
        severity=severity,
        guidance=guidance,
        semgrep_yaml=semgrep_yaml,
    )
    _apply(row, rule, semgrep_yaml)
    if enabled is not None:
        row.enabled = enabled
    row.updated_at = now
    session.flush()
    return row


def patch_rule(
    session: Session,
    row: StandardRule,
    *,
    enabled: bool | None,
    severity: str | None,
    now: datetime,
) -> StandardRule:
    if severity is not None:
        _check_severity(severity)
        row.severity = severity
    if enabled is not None:
        row.enabled = enabled
    row.updated_at = now
    session.flush()
    return row


def _check_severity(severity: str) -> None:
    validate_severity(severity)


def set_suggestion_status(
    session: Session, row: StandardRule, *, accept: bool, now: datetime
) -> StandardRule:
    if row.status != "suggested":
        raise NotASuggestion()
    if accept and row.project_id is not None:
        clash = session.scalar(
            select(StandardRule.id).where(
                StandardRule.organization_id == row.organization_id,
                StandardRule.project_id.is_(None),
                StandardRule.key == row.key,
                StandardRule.status == "active",
            ).limit(1)
        )
        if clash is not None:
            raise OrgKeyActive()
    row.status = "active" if accept else "rejected"
    row.enabled = accept
    row.updated_at = now
    session.flush()
    return row


def override_rule(
    session: Session,
    project: Project,
    *,
    key: str,
    enabled: bool | None,
    severity: str | None,
    now: datetime,
) -> StandardRule | None:
    """Create or update the project row overriding the ACTIVE org rule ``key``.

    Returns None when there is no active org rule with that key.
    """
    org_row = session.scalars(
        select(StandardRule).where(
            StandardRule.organization_id == project.organization_id,
            StandardRule.project_id.is_(None),
            StandardRule.key == key,
            StandardRule.status == "active",
        )
    ).first()
    if org_row is None:
        return None
    if severity is not None:
        _check_severity(severity)
    row = session.scalars(
        select(StandardRule).where(
            StandardRule.organization_id == project.organization_id,
            StandardRule.project_id == project.id,
            StandardRule.key == key,
        )
    ).first()
    if row is not None and row.status != "active":
        raise NotActive()
    if row is None:
        row = StandardRule(
            organization_id=project.organization_id,
            project_id=project.id,
            key=org_row.key,
            title=org_row.title,
            kind=org_row.kind,
            ecosystem=org_row.ecosystem,
            severity=org_row.severity,
            guidance=org_row.guidance,
            semgrep_yaml=org_row.semgrep_yaml,
            enabled=org_row.enabled,
            status="active",
            origin=org_row.origin,
            pack=org_row.pack,
        )
        try:
            with session.begin_nested():
                session.add(row)
        except IntegrityError as exc:
            if _is_key_violation(exc):
                raise KeyExists() from None
            raise
    if severity is not None:
        row.severity = severity
    if enabled is not None:
        row.enabled = enabled
    row.updated_at = now
    session.flush()
    return row


# ---------------------------------------------------------------- tool pipeline

# Windows device names: "nul.yml" would open the NUL device, not a file.
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _rule_file_name(key: str) -> str:
    """``<key>.yml``; ``_<key>.yml`` when the key's stem is a Windows device name.

    ``KEY_RE`` keys start with ``[a-z0-9]``, so no key's own file name begins with ``_``:
    the escaped name cannot collide with another key's (``nul`` vs ``rule-nul``).
    The file name never reaches a finding: semgrep's ``check_id`` is the rule's own id
    behind the directory prefix."""
    stem = key.split(".", 1)[0]
    return f"_{key}.yml" if stem in _DEVICE_NAMES else f"{key}.yml"


def _render_stored(row: StandardRule) -> str | None:
    """Canonical YAML rebuilt from the stored rule body, or None when it no longer
    validates. The owner's raw YAML is never written through."""
    try:
        rule = validate_rule_fields(
            key=row.key,
            title=row.title,
            kind=row.kind,
            ecosystem=row.ecosystem,
            severity=row.severity,
            guidance=row.guidance,
            semgrep_yaml=row.semgrep_yaml,
        )
        text = build_semgrep_yaml(rule)
        validate_rendered(text)
    except ValueError:  # RuleError included; no message is kept (it is fixed anyway)
        return None
    return text


def write_standards_dir(
    session: Session,
    project: Project,
    parent: Path,
    *,
    settings: Settings | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> Path | None:
    """Write this project's active executable effective rules for one tool run
    (ecosystem-filtered by ``snapshot_id``, the PR head being scanned, when given).

    Creates a fresh directory under ``parent`` (created if missing) holding one canonical
    file per rule, named ``<key>.yml``. A rule that no longer validates is skipped and
    counted. Returns None, creating nothing, when standards are disabled or no rule is
    written. The caller removes the directory (``shutil.rmtree``) in a ``finally``.

    Permissions: the directory is 0755 and files 0644 so the container user (uid 65534)
    can read them on a Linux host. On Windows ``chmod`` only toggles read-only; Docker
    Desktop bind mounts are readable by every container user (verified live).
    """
    if settings is not None and not settings.standards_enabled:
        return None
    rows = effective_rules(session, project, kinds=("executable",), snapshot_id=snapshot_id)
    if not rows:
        return None
    rendered: list[tuple[str, str]] = []
    skipped = 0
    for row in rows:
        text = _render_stored(row)
        if text is None:
            skipped += 1
        else:
            rendered.append((_rule_file_name(row.key), text))
    if not rendered:
        log.info("standards: rule files written=0 skipped=%d", skipped)
        return None
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="run-", dir=parent)).resolve()
    try:
        for name, text in rendered:
            path = directory / name
            with open(path, "x", encoding="ascii", newline="\n") as fh:
                fh.write(text)
            os.chmod(path, 0o644)
        os.chmod(directory, 0o755)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    log.info("standards: rule files written=%d skipped=%d", len(rendered), skipped)
    return directory


__all__ = [
    "AdoptConflict",
    "AdoptResult",
    "NotActive",
    "KeyExists",
    "NotASuggestion",
    "OrgKeyActive",
    "RuleError",
    "adopt_pack",
    "create_rule",
    "detected_ecosystems",
    "latest_import_snapshot",
    "effective_rules",
    "override_rule",
    "patch_rule",
    "resolve_effective",
    "set_suggestion_status",
    "update_rule",
    "validate_fields",
    "write_standards_dir",
]
