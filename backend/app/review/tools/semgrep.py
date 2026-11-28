"""Semgrep adapter: our offline rule pack (``rules/semgrep``) over the snapshot.

Verified against semgrep/semgrep:1.99.0 under the sandbox hardening:
- The image has no entrypoint (argv starts with ``semgrep``) and no HOME for uid 65534;
  semgrep writes ``~/.semgrep/settings.yml`` on start and crashes on the read-only root
  ("Read-only file system: '/.semgrep'", exit 1, empty stdout) unless ``HOME=/tmp``.
- ``--config /rules`` loads only the YAML rule files under the rules mount; ``check_id``
  carries the config path as a prefix (``rules.semgrep.codeguard.python.eval-exec``),
  which is stripped back to the ``codeguard.`` id.
- A repo ``.semgrepignore`` hides files from the scan; ``--x-ignore-semgrepignore-files``
  disables it (our ``--exclude`` list still applies). ``--disable-nosem`` stops inline
  ``nosemgrep``/``nosem`` comments in the reviewed code from suppressing findings.
- Exit 0 with or without findings (no ``--error``); a run prints one JSON object with
  ``results`` and ``errors``. A crash prints nothing (exit 1 for the HOME crash above), so
  empty stdout is a failure, never "no findings".
- ``extra.lines`` holds the matched source (OSS may say ``requires login`` instead; then
  the snippet is left empty for the runner to re-slice from the snapshot).
"""

import json
from types import MappingProxyType

from app.config import Settings
from app.review.tools.normalize import bounded, norm_severity, rel_path
from app.review.tools.types import ToolFinding

_ARGS = (
    "semgrep", "scan",
    "--config", "/rules",
    "--json", "--quiet",
    "--metrics", "off",
    "--disable-version-check",
    "--no-git-ignore",
    "--x-ignore-semgrepignore-files",
    "--disable-nosem",
    "--timeout", "20",
    "--max-target-bytes", "1000000",
    "--exclude", "node_modules",
    "--exclude", "vendor",
    "--exclude", "dist",
    "--exclude", "build",
    "--exclude", ".git",
    "--exclude", "*.min.js",
    "/src",
)
_NATIVE_SEVERITY = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
_CONFIDENCES = ("high", "medium", "low")
_GENERIC_WHY = "Semgrep matched a code pattern associated with a security problem."
_PREFIX = "codeguard."
_NO_LINES = "requires login"
# paths.skipped reasons that are deliberate (our --exclude list, .git, files no rule
# targets), not coverage gaps.
_EXPECTED_SKIPS = frozenset({
    "cli_exclude_flags_match",
    "cli_include_flags_do_not_match",
    "always_skipped",
    "wrong_language",
    "irrelevant_rule",
})  # "minified" is semgrep's own heuristic (an author can trigger it): counted as a gap.
_TITLE_MAX = 512
_TEXT_MAX = 2000
_RULE_MAX = 200


def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _rule_id(check_id: object) -> str:
    """The id from its ``codeguard.`` segment on; the whole id if there is none."""
    if not isinstance(check_id, str) or not check_id:
        return ""
    if check_id.startswith(_PREFIX):
        return check_id
    i = check_id.find("." + _PREFIX)
    return check_id[i + 1 :] if i >= 0 else check_id


def _snippet(lines: object) -> str:
    if not isinstance(lines, str) or lines.strip() == _NO_LINES:
        return ""
    return bounded(lines.replace("\r\n", "\n").rstrip("\r\n"), _TEXT_MAX)


def _confidence(value: object) -> str:
    if isinstance(value, str) and value.strip().lower() in _CONFIDENCES:
        return value.strip().lower()
    return "medium"


def _text(value: object) -> str:
    return bounded(value, _TEXT_MAX) if isinstance(value, str) else ""


class SemgrepAdapter:
    name = "semgrep"
    uses_rules = True
    ok_exit_codes = frozenset({0, 1})
    mask_paths: tuple[str, ...] = ()
    # Passed as ContainerSpec.env: a writable HOME on the container's tmpfs.
    env = MappingProxyType({"HOME": "/tmp"})

    def image(self, settings: Settings) -> str:
        return settings.semgrep_image

    def spec_args(self, settings: Settings) -> list[str]:
        # settings.extra_semgrep_rules_dir is deferred (needs a second mount in the runner).
        return list(_ARGS)

    def parse(self, stdout: bytes) -> list[ToolFinding]:
        text = stdout.decode("utf-8")  # UnicodeDecodeError is a ValueError
        if not text.strip():
            # A clean run prints {"results": [], ...}; nothing at all means semgrep failed.
            raise ValueError("semgrep produced no report")
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("semgrep report has no results array")
        # data["errors"] (parse/timeout problems in the scanned code) is never stored.
        findings: list[ToolFinding] = []
        for item in data["results"]:
            finding = self._finding(item)
            if finding is not None:
                findings.append(finding)
        return findings

    def scan_gaps(self, stdout: bytes) -> int:
        """Files semgrep did not fully scan: distinct paths in ``errors[]`` (parse
        failures, per-file timeouts, OOM) and in ``paths.skipped`` for an unexpected
        reason, plus each error without a path. Only the count leaves this method:
        error messages quote the scanned source.

        semgrep 1.99 reports ``paths.skipped`` only with ``--verbose`` (which conflicts
        with ``--quiet``), so files over ``--max-target-bytes`` are not counted (verified
        live); the key is still read in case a version reports it.
        """
        data = json.loads(stdout.decode("utf-8"))
        if not isinstance(data, dict):
            return 0
        paths: set[str] = set()
        pathless = 0
        errors = data.get("errors")
        for item in errors if isinstance(errors, list) else ():
            path = item.get("path") if isinstance(item, dict) else None
            if isinstance(path, str) and path:
                paths.add(path)
            else:
                pathless += 1
        skipped = _dict(data.get("paths")).get("skipped")
        for item in skipped if isinstance(skipped, list) else ():
            if not isinstance(item, dict) or item.get("reason") in _EXPECTED_SKIPS:
                continue
            path = item.get("path")
            if isinstance(path, str) and path:
                paths.add(path)
        return len(paths) + pathless

    def _finding(self, item: object) -> ToolFinding | None:
        if not isinstance(item, dict):
            return None
        path = rel_path(item.get("path"))
        start = _line(_dict(item.get("start")).get("line"))
        if path is None or start is None:
            return None
        end = max(_line(_dict(item.get("end")).get("line")) or start, start)

        extra = _dict(item.get("extra"))
        meta = _dict(extra.get("metadata"))
        native = extra.get("severity")
        fallback = _NATIVE_SEVERITY.get(native.upper() if isinstance(native, str) else "", "medium")
        rule_id = bounded(_rule_id(item.get("check_id")), _RULE_MAX) or "unknown"
        fix = _text(extra.get("fix")) or _text(meta.get("fix"))

        return ToolFinding(
            tool=self.name,
            rule_id=rule_id,
            severity=norm_severity(meta.get("severity"), fallback),
            title=bounded(rule_id.rsplit(".", 1)[-1], _TITLE_MAX) or "unknown",
            description=_text(extra.get("message")),
            path=path,
            start_line=start,
            end_line=end,
            snippet=_snippet(extra.get("lines")),
            why=_text(meta.get("why")) or _GENERIC_WHY,
            suggested_fix=fix or None,
            confidence=_confidence(meta.get("confidence")),
        )


ADAPTER = SemgrepAdapter()
