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
- Owner standards (Plan 3B) are mounted at ``/standards`` and added with a second
  ``--config /standards`` before ``/src``; their ``check_id`` is
  ``standards.standards.<key>`` (verified live), normalised to ``standards.<key>``. Their
  finding title is the rule's ``message`` (the owner's validated title, which may not
  hold a ``$X`` placeholder, so no scanned code is substituted into it). A standards rule
  that semgrep cannot load makes it exit 2 while still printing every other rule's
  results; ``accepts_exit`` accepts exactly that case and the runner records a count.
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
_STD = "standards."
_STD_MOUNT = _STD + _STD
_NO_LINES = "requires login"
# Semgrep exits 2 when a rule in the config does not load ("Rule parse error", for example
# a pattern that does not parse as the rule's language) yet still scans with every other
# rule and prints the full report. Our validator cannot parse patterns, so an owner rule
# can reach that state; it must not discard the built-in security findings.
_RULE_LOAD_EXIT = 2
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
    """Our rule id from a ``check_id`` that carries the config path as a prefix.

    Owner standards mounted at ``/standards`` arrive as ``standards.standards.<key>``
    (verified live); one ``standards.`` is the mount prefix. Otherwise the id runs from
    its first ``standards.`` segment, then from its ``codeguard.`` segment; the whole id
    if there is neither. Standards are checked first so an owner key such as
    ``codeguard.x`` can never pass for a built-in rule.
    """
    if not isinstance(check_id, str) or not check_id:
        return ""
    if check_id.startswith(_STD_MOUNT):
        return check_id[len(_STD) :]
    for prefix in (_STD, _PREFIX):
        if check_id.startswith(prefix):
            return check_id
        i = check_id.find("." + prefix)
        if i >= 0:
            return check_id[i + 1 :]
    return check_id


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


def _report(stdout: bytes) -> dict:
    data = json.loads(stdout.decode("utf-8"))
    return data if isinstance(data, dict) else {}


def _errors(data: dict) -> list:
    errors = data.get("errors")
    return errors if isinstance(errors, list) else []


def _is_standards_rule_error(item: object) -> bool:
    """A pathless error naming one owner standards rule (a rule that did not load)."""
    if not isinstance(item, dict) or item.get("path"):
        return False
    return _rule_id(item.get("rule_id")).startswith(_STD)


class SemgrepAdapter:
    name = "semgrep"
    uses_rules = True
    ok_exit_codes = frozenset({0, 1})
    mask_paths: tuple[str, ...] = ()
    # Inserted before "/src" when the run has owner standards mounted at /standards.
    standards_args: tuple[str, ...] = ("--config", "/standards")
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
        data = _report(stdout)
        paths: set[str] = set()
        pathless = 0
        for item in _errors(data):
            if _is_standards_rule_error(item):
                continue  # counted by standards_rule_errors, not a coverage gap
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

    def standards_rule_errors(self, stdout: bytes) -> int:
        """Distinct owner standards rules semgrep could not load (count only)."""
        ids = {
            _rule_id(item.get("rule_id"))
            for item in _errors(_report(stdout))
            if _is_standards_rule_error(item)
        }
        return len(ids)

    def accepts_exit(self, exit_code: object, stdout: bytes) -> bool:
        """Exit 2 is accepted only for a full report whose every error-level entry is an
        owner standards rule that did not load (verified live: semgrep 1.99 still scans
        with the other rules and prints all their results)."""
        if exit_code != _RULE_LOAD_EXIT:
            return False
        try:
            data = _report(stdout)
        except ValueError:
            return False
        if not isinstance(data.get("results"), list):
            return False
        fatal = [
            e for e in _errors(data) if not isinstance(e, dict) or e.get("level") != "warn"
        ]
        return bool(fatal) and all(_is_standards_rule_error(e) for e in fatal)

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
        title = bounded(rule_id.rsplit(".", 1)[-1], _TITLE_MAX) or "unknown"
        if rule_id.startswith(_STD):
            # The message of an owner rule is its validated title, which may not hold a
            # $X placeholder, so semgrep substitutes no scanned code into it.
            title = bounded(_text(extra.get("message")), _TITLE_MAX) or title

        return ToolFinding(
            tool=self.name,
            rule_id=rule_id,
            severity=norm_severity(meta.get("severity"), fallback),
            title=title,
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
