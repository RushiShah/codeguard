"""Hotspots of a whole-codebase scan: the files most worth a closer (AI) look.

``rank_hotspots`` reads the scan's snapshot through the code index (``build_index``, so
the same ``max_index_files``/``max_index_file_bytes`` limits apply) and scores each
candidate file. Candidates are non-binary files of at most ``max_index_file_bytes`` that
the index parsed, plus such files holding a tool finding (e.g. a config file gitleaks
flagged). Scores are config-free constants below; ties are broken by path, so the same
inputs always give the same order. Reasons are fixed short strings (never file text).
Reading files here is for ranking only: nothing read is kept or sent anywhere.
"""
import re
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingestion.store import SnapshotStore
from app.models import Scan, ScanFinding, SnapshotFile
from app.review.index.build import CodeIndex, build_index, is_test_path
from app.scan.gaps import _gap

MAX_HOTSPOTS = 50  # ranked files kept (stored on scan.stats and used for hotspot_rank)

# Weights (points per unit), all config-free:
CALLER_WEIGHT = 1.5  # per caller from another non-test file, name-matched, ambiguity-shared
CALLER_CAP = 20  # callers counted at most (keeps one utility module from swamping all)
SIZE_WEIGHT = 3.0  # at most this many points for size, reached at SIZE_CAP bytes
SIZE_CAP = 50_000  # bytes; larger files score no more (a bounded complexity proxy)
LARGE_FILE = SIZE_CAP // 2  # "large file" reason from here
SEVERITY_POINTS = {"critical": 8.0, "high": 5.0, "medium": 3.0, "low": 1.0, "info": 0.5}
FINDINGS_CAP = 40.0  # tool-finding points at most, so a noisy file cannot hide all others
SECURITY_POINTS = 6.0  # a security-sensitive path or file name
UNTESTED_POINTS = 2.0  # a parsed, non-test file none of whose symbols a test references

REASON_CALLERS = "called from other files"
REASON_SIZE = "large file"
REASON_FINDINGS = "tool findings"
REASON_SECURITY = "security-sensitive path"
REASON_UNTESTED = "no test references it"

# Linear time: one alternation of literal words over the lower-cased path.
_SECURITY = re.compile(
    r"auth|login|passw|token|crypto|sql|query|upload|payment|admin|middleware|route|controller"
)


@dataclass(frozen=True)
class Hotspot:
    path: str
    score: float
    reasons: list[str]


def _fan_in(index: CodeIndex, path: str) -> float:
    """Callers of the file's symbols from other non-test files. A name defined in several
    files shares its callers between them (the call graph is name-matched)."""
    fi = index.files[path]
    total = 0.0
    for name in sorted({s.name for s in fi.symbols}):
        definers = {s.path for s in index.symbols_named(name)} or {path}
        callers = sum(
            1 for r in index.references_to(name)
            if r.path != path and not is_test_path(r.path)
        )
        total += callers / len(definers)
    return total


def _untested(index: CodeIndex, path: str) -> bool:
    if is_test_path(path):
        return False
    return not any(index.test_references_to(s.name) for s in index.files[path].symbols)


def rank_hotspots(
    session: Session, store: SnapshotStore, scan: Scan, settings: Settings
) -> tuple[list[Hotspot], list[dict]]:
    """(at most ``MAX_HOTSPOTS`` hotspots, best first; extra gaps such as ``index_limit``)."""
    files = [
        (path, int(size), bool(binary))
        for path, size, binary in session.execute(
            select(SnapshotFile.path, SnapshotFile.size_bytes, SnapshotFile.is_binary).where(
                SnapshotFile.snapshot_id == scan.snapshot_id
            )
        )
    ]
    points: dict[str, float] = defaultdict(float)
    for path, severity in session.execute(
        select(ScanFinding.path, ScanFinding.severity).where(
            ScanFinding.scan_id == scan.id, ScanFinding.source == "tool_confirmed"
        )
    ):
        points[path] += SEVERITY_POINTS.get(severity, 0.0)

    index = build_index(lambda p: store.get(scan.snapshot_id, p), files, settings)

    ranked: list[Hotspot] = []
    for path, size, binary in files:
        if binary or size > settings.max_index_file_bytes:
            continue
        indexed = path in index.files
        if not indexed and path not in points:
            continue
        score = 0.0
        reasons: list[str] = []
        if indexed:
            callers = _fan_in(index, path)
            if callers > 0:
                score += CALLER_WEIGHT * min(callers, CALLER_CAP)
                reasons.append(REASON_CALLERS)
            score += SIZE_WEIGHT * min(size, SIZE_CAP) / SIZE_CAP
            if size >= LARGE_FILE:
                reasons.append(REASON_SIZE)
        if points.get(path):
            score += min(points[path], FINDINGS_CAP)
            reasons.append(REASON_FINDINGS)
        if _SECURITY.search(path.lower()) is not None:
            score += SECURITY_POINTS
            reasons.append(REASON_SECURITY)
        if indexed and _untested(index, path):
            score += UNTESTED_POINTS
            reasons.append(REASON_UNTESTED)
        if score > 0:
            ranked.append(Hotspot(path, round(score, 3), reasons))
    ranked.sort(key=lambda h: (-h.score, h.path))

    gaps: list[dict] = []
    skipped = index.stats.files_skipped_limit
    if skipped:
        gaps.append(_gap(
            "index_limit", skipped,
            f"code index limit of {settings.max_index_files} files reached: "
            f"{skipped} file(s) not ranked as hotspots",
        ))
    return ranked[:MAX_HOTSPOTS], gaps
