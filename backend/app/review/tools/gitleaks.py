"""Gitleaks adapter: secret scanning of the snapshot with our config only.

Verified against zricethezav/gitleaks:v8.21.2 under the sandbox hardening:
- ``dir`` has no ``--no-git`` flag (exit 126 if passed); it never reads git history.
- ``--report-path -`` writes a file named ``-`` (fails on the read-only root);
  ``/dev/stdout`` sends the JSON report to stdout, logs go to stderr.
- ``--config`` takes precedence over the repository's own ``.gitleaks.toml``.
- ``--ignore-gitleaks-allow`` stops ``gitleaks:allow`` comments in the reviewed code from
  suppressing findings.
- Exit 0 = no leaks (stdout ``[]``), 1 = leaks found (and also gitleaks' own fatal errors,
  which print nothing to stdout, so empty stdout is a failure, never "no findings").
- gitleaks always reads ``<scan path>/.gitleaksignore`` (no flag disables it), so that file
  is masked with an empty file (``mask_paths``).
- ``--max-target-megabytes 1`` compares whole megabytes: files up to just under 2 MB are
  still scanned.
"""

import json

from app.config import Settings
from app.review.tools.normalize import bounded, redact, rel_path
from app.review.tools.types import ToolFinding

_WHY = (
    "Committed secrets can be extracted from the repository by anyone with read access "
    "and must be rotated."
)
_FIX = (
    "Remove the secret from the code, rotate it, and load it from the environment "
    "or a secret manager."
)
_ARGS = (
    "dir", "/src",
    "--no-banner",
    "--redact",
    "--ignore-gitleaks-allow",
    "--exit-code", "1",
    "--config", "/rules/gitleaks.toml",
    "--report-format", "json",
    "--report-path", "/dev/stdout",
    "--max-target-megabytes", "1",
    # Default "." (the container cwd) would be read too; point it at our empty file.
    "--gitleaks-ignore-path", "/rules/empty",
)
_TITLE_MAX = 512
_TEXT_MAX = 2000
_RULE_MAX = 200


def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


class GitleaksAdapter:
    name = "gitleaks"
    uses_rules = True
    ok_exit_codes = frozenset({0, 1})
    mask_paths = (".gitleaksignore",)

    def image(self, settings: Settings) -> str:
        return settings.gitleaks_image

    def spec_args(self, settings: Settings) -> list[str]:
        return list(_ARGS)

    def parse(self, stdout: bytes) -> list[ToolFinding]:
        text = stdout.decode("utf-8")  # UnicodeDecodeError is a ValueError
        if not text.strip():
            # A clean run prints "[]"; nothing at all means gitleaks itself failed.
            raise ValueError("gitleaks produced no report")
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("gitleaks report is not a JSON array")
        findings: list[ToolFinding] = []
        for item in data:
            finding = self._finding(item)
            if finding is not None:
                findings.append(finding)
        return findings

    def _finding(self, item: object) -> ToolFinding | None:
        if not isinstance(item, dict):
            return None
        path = rel_path(item.get("File"))
        start = _line(item.get("StartLine"))
        if path is None or start is None:
            return None
        end = _line(item.get("EndLine")) or start
        end = max(end, start)

        line = item.get("Line")
        raw = line if isinstance(line, str) and line else item.get("Match")
        raw = raw if isinstance(raw, str) else ""
        secret = item.get("Secret")
        if isinstance(secret, str) and secret:
            # Redact (all secrets in one call) before truncating, so a cut can't hide one.
            snippet = bounded(redact(raw, [secret]), _TEXT_MAX)
        else:
            # Fail closed: the Match contains the secret by construction, and with no
            # Secret to redact we cannot tell which part it is, so store nothing.
            snippet = ""

        description = bounded(item.get("Description"), _TEXT_MAX)
        return ToolFinding(
            tool=self.name,
            rule_id=bounded(item.get("RuleID"), _RULE_MAX) or "unknown",
            severity="high",
            title=bounded(f"Possible secret: {description}", _TITLE_MAX),
            description=description,
            path=path,
            start_line=start,
            end_line=end,
            snippet=snippet,
            why=_WHY,
            suggested_fix=_FIX,
            confidence="medium",
        )


ADAPTER = GitleaksAdapter()
