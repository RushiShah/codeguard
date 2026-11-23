"""Shared value types for the deterministic analysis tools (Semgrep, Gitleaks, Ruff)."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.config import Settings


@dataclass(frozen=True)
class ToolFinding:
    """One normalized tool finding.

    ``severity`` is critical|high|medium|low|info; ``confidence`` is high|medium|low.
    ``path`` is snapshot-relative POSIX. Lines are 1-based inclusive.
    """

    tool: str
    rule_id: str
    severity: str
    title: str
    description: str
    path: str
    start_line: int
    end_line: int
    snippet: str
    why: str
    suggested_fix: str | None
    confidence: str


@dataclass(frozen=True)
class ContainerSpec:
    """A sandboxed tool invocation.

    ``src_dir`` is mounted read-only at ``/src``; ``rules_dir`` (when set) read-only at
    ``/rules``. ``args`` is everything after the image name.
    """

    image: str
    args: list[str]
    src_dir: Path
    rules_dir: Path | None


@dataclass(frozen=True)
class ContainerResult:
    """Outcome of one container run.

    ``status`` is ok|timeout|output_too_large|unavailable|failed. ``exit_code`` is the
    tool's own exit code (acceptability is the caller's decision). ``stdout`` is raw.
    """

    status: str
    exit_code: int | None
    stdout: bytes
    duration_ms: int


@dataclass
class ToolRunResult:
    """Outcome of one tool: ``status`` is ok|unavailable|timeout|failed|output_too_large."""

    tool: str
    status: str
    findings: list[ToolFinding]
    duration_ms: int
    version: str | None
    error: str | None
    findings_total: int


class ToolAdapter(Protocol):
    name: str
    uses_rules: bool
    ok_exit_codes: frozenset[int]

    def image(self, settings: "Settings") -> str: ...

    def spec_args(self, settings: "Settings") -> list[str]: ...

    def parse(self, stdout: bytes) -> list[ToolFinding]:
        """Findings with snapshot-relative paths; raises ValueError on unparseable output."""
        ...
