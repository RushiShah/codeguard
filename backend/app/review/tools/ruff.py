"""Ruff adapter: syntax and likely-runtime-error checks over the snapshot.

Verified against ghcr.io/astral-sh/ruff:0.8.4 under the sandbox hardening:
- The image entrypoint is ``/ruff``, so argv starts with the subcommand (``check``).
- ``--isolated`` ignores every ``ruff.toml``/``.ruff.toml``/``pyproject.toml`` in the
  repository (one with ``exclude = ["*"]``/``ignore = ["ALL"]`` hides everything without it).
- ``--ignore-noqa`` stops ``# noqa`` and ``# ruff: noqa`` comments in the reviewed code
  from suppressing findings.
- ``--no-respect-gitignore`` stops ``.gitignore``, ``.ignore`` and ``.git/info/exclude``
  from hiding files (they apply when the snapshot contains a ``.git`` directory).
- ``--extend-exclude`` adds to ruff's default excludes (``.git``, ``.venv``, ``venv``,
  ``.tox``, ``site-packages``, ...); ``--exclude`` would replace them.
- ``--no-cache`` runs fine on the read-only root as uid 65534 (no HOME needed).
- Exit 0 with no findings (stdout ``[]``), 1 with findings, 2 on ruff's own errors
  (empty stdout), so empty stdout is a failure, never "no findings".
- ``filename`` is absolute (``/src/...``). Syntax errors have ``code: null``. Notebook
  findings carry a ``cell`` number and cell-relative rows, which do not map to lines of
  the ``.ipynb`` file, so they are dropped.
"""

import json

from app.config import Settings
from app.review.tools.normalize import bounded, rel_path
from app.review.tools.types import ToolFinding

_WHY = "Reported by Ruff as a likely runtime error or syntax problem."
_EXCLUDES = ("node_modules", "vendor", "dist", "build")
_HIGH_PREFIXES = ("E9", "F63", "F7")
_SYNTAX_ERROR = "syntax-error"
_TITLE_MAX = 512
_TEXT_MAX = 2000
_RULE_MAX = 200


def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: object, limit: int = _TEXT_MAX) -> str:
    return bounded(value, limit) if isinstance(value, str) else ""


class RuffAdapter:
    name = "ruff"
    uses_rules = False
    ok_exit_codes = frozenset({0, 1})
    mask_paths: tuple[str, ...] = ()

    def image(self, settings: Settings) -> str:
        return settings.ruff_image

    def spec_args(self, settings: Settings) -> list[str]:
        args = [
            "check", "/src",
            "--isolated",
            "--output-format", "json",
            "--select", settings.ruff_select,
            "--no-cache",
            "--ignore-noqa",
            "--no-respect-gitignore",
            "--force-exclude",
        ]
        for pattern in _EXCLUDES:
            args += ["--extend-exclude", pattern]
        return args

    def parse(self, stdout: bytes) -> list[ToolFinding]:
        text = stdout.decode("utf-8")  # UnicodeDecodeError is a ValueError
        if not text.strip():
            # A clean run prints "[]"; nothing at all means ruff itself failed.
            raise ValueError("ruff produced no report")
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("ruff report is not a JSON array")
        findings: list[ToolFinding] = []
        for item in data:
            finding = self._finding(item)
            if finding is not None:
                findings.append(finding)
        return findings

    def _finding(self, item: object) -> ToolFinding | None:
        if not isinstance(item, dict) or item.get("cell") is not None:
            return None
        path = rel_path(item.get("filename"))
        start = _line(_dict(item.get("location")).get("row"))
        if path is None or start is None:
            return None
        end = max(_line(_dict(item.get("end_location")).get("row")) or start, start)

        code = item.get("code")
        if isinstance(code, str) and code:
            rule_id = bounded("ruff:" + code, _RULE_MAX)
            severity = "high" if code.startswith(_HIGH_PREFIXES) else "medium"
        else:
            rule_id = "ruff:" + _SYNTAX_ERROR
            severity = "high"

        message = item.get("message")
        fix = _text(_dict(item.get("fix")).get("message"))
        return ToolFinding(
            tool=self.name,
            rule_id=rule_id,
            severity=severity,
            title=_text(message, _TITLE_MAX) or rule_id,
            description=_text(message),
            path=path,
            start_line=start,
            end_line=end,
            snippet="",
            why=_WHY,
            suggested_fix=fix or None,
            confidence="high",
        )


ADAPTER = RuffAdapter()
