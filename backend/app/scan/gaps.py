"""Coverage gaps of a whole-codebase scan: what the tools did not look at.

Every gap is ``{"kind", "count", "detail", "examples"}``. Details are fixed strings built
from counts and tool names only (never tool output, stderr or exception text); examples
are at most 5 paths, each cut to 200 characters.
"""
from app.review.tools.runner import SnapshotToolResult

GAP_KINDS = (
    "file_too_large", "binary_skipped", "tool_not_run", "tool_partial",
    "findings_capped", "nothing_scannable", "index_limit", "ai_not_run", "ai_partial",
)
SEMGREP_MAX_BYTES = 1_000_000
MAX_EXAMPLES = 5
EXAMPLE_MAX = 200


def _gap(kind: str, count: int, detail: str, examples: list[str] | None = None) -> dict:
    return {
        "kind": kind,
        "count": count,
        "detail": detail,
        "examples": [p[:EXAMPLE_MAX] for p in (examples or [])[:MAX_EXAMPLES]],
    }


def compute_tool_gaps(
    files: list[tuple[str, int, bool]], results: list[SnapshotToolResult], cap: int
) -> list[dict]:
    gaps: list[dict] = []
    too_large = sorted(p for p, size, binary in files if not binary and size > SEMGREP_MAX_BYTES)
    if too_large:
        gaps.append(_gap(
            "file_too_large", len(too_large),
            f"files over {SEMGREP_MAX_BYTES} bytes are skipped by the tools", too_large,
        ))
    binaries = sorted(p for p, _, binary in files if binary)
    if binaries:
        gaps.append(_gap("binary_skipped", len(binaries), "binary files are not scanned", binaries))
    for r in results:
        if r.status != "ok":
            gaps.append(_gap("tool_not_run", 1, f"{r.tool}: {r.status}"))
        elif r.scan_gaps:
            gaps.append(_gap(
                "tool_partial", r.scan_gaps, f"{r.tool}: {r.scan_gaps} file(s) not fully scanned"
            ))
        if r.findings_total > len(r.findings):
            gaps.append(_gap(
                "findings_capped", r.findings_total - len(r.findings),
                f"{r.tool}: kept {len(r.findings)} of {r.findings_total} findings (limit {cap})",
            ))
    if not any(not binary for _, _, binary in files) or not any(
        r.status == "ok" for r in results
    ):
        gaps.append(_gap("nothing_scannable", 1, "no file was scanned by any tool"))
    return gaps
