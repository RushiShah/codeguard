"""Scan stage 1: run the deterministic tools on the scan's snapshot and store the results.

``run_scan_tools`` flushes but never commits (the worker owns the transaction). It does
nothing unless the scan, its project and its snapshot all belong to the scan's
organization and the scan is still queued/running.
"""
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.store import SnapshotStore
from app.models import Job, Project, Scan, ScanFinding, ScanToolRun, Snapshot, SnapshotFile
from app.review.ai.context import redact_text
from app.review.jobs import enqueue
from app.review.tools.runner import run_tools_on_snapshot
from app.review.tools.sandbox import run_container
from app.scan.gaps import compute_tool_gaps

log = logging.getLogger(__name__)


def enqueue_scan(session: Session, scan: Scan) -> Job | None:
    return enqueue(session, "scan_tools", str(scan.id), {"scan_id": str(scan.id)})


def _safe(text):
    """Line-preserving redaction of stored tool text: the runner masks a snippet only
    against the secret tool's lines, which are missing when that tool did not run."""
    return redact_text(text) if isinstance(text, str) and text else text


def run_scan_tools(
    session: Session, store: SnapshotStore, scan: Scan, settings: Settings,
    *, run=run_container, clock=time.monotonic,
) -> None:
    if scan.status not in ("queued", "running"):
        return
    project = session.get(Project, scan.project_id)
    snapshot = session.get(Snapshot, scan.snapshot_id)
    if (
        project is None
        or snapshot is None
        or project.organization_id != scan.organization_id
        or snapshot.organization_id != scan.organization_id
        or snapshot.project_id != project.id
    ):
        return
    # No row lock and no uncommitted write while the containers run (see worker
    # JOB_LEASE_S): everything is loaded first, the scan is locked and written afterwards.
    started_at = datetime.now(timezone.utc)
    files = [
        (path, int(size), bool(binary))
        for path, size, binary in session.execute(
            select(SnapshotFile.path, SnapshotFile.size_bytes, SnapshotFile.is_binary).where(
                SnapshotFile.snapshot_id == snapshot.id
            )
        )
    ]
    cap = settings.scan_max_findings_per_tool
    results = run_tools_on_snapshot(
        session, store, snapshot.id, project, settings,
        max_findings_per_tool=cap, run=run, clock=clock,
    )

    session.refresh(scan, with_for_update=True)  # short lock: re-check, then write
    if scan.status not in ("queued", "running"):
        return
    scan.status = "running"
    scan.started_at = started_at
    session.execute(delete(ScanFinding).where(ScanFinding.scan_id == scan.id))
    session.execute(delete(ScanToolRun).where(ScanToolRun.scan_id == scan.id))
    for r in results:
        session.add(ScanToolRun(
            organization_id=scan.organization_id, scan_id=scan.id, tool=r.tool,
            status=r.status, version=None, duration_ms=r.duration_ms,
            findings_total=r.findings_total, findings_stored=len(r.findings), error=r.error,
        ))
        for sf in r.findings:
            fd = sf.finding
            session.add(ScanFinding(
                organization_id=scan.organization_id, scan_id=scan.id, tool=r.tool,
                rule_id=fd.rule_id, severity=fd.severity, confidence=fd.confidence,
                source="tool_confirmed", title=_safe(fd.title),
                description=_safe(fd.description),
                path=fd.path, start_line=fd.start_line, end_line=fd.end_line,
                snippet=_safe(fd.snippet), why=_safe(fd.why),
                suggested_fix=_safe(fd.suggested_fix),
                fingerprint=sf.fingerprint, triage=None, hotspot_rank=None,
            ))
    scan.gaps = compute_tool_gaps(files, results, cap)
    session.flush()
