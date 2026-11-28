import json
from pathlib import Path

import pytest

from app.config import Settings
from app.review.tools.semgrep import ADAPTER
from app.review.tools.types import ToolFinding

BS = chr(92)
SAMPLE = Path(__file__).parent / "samples" / "semgrep.json"
GENERIC_WHY = "Semgrep matched a code pattern associated with a security problem."


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _result(**over) -> dict:
    base = {
        "check_id": "rules.semgrep.codeguard.python.eval-exec",
        "path": "/src/app/run.py",
        "start": {"line": 2, "col": 12, "offset": 30},
        "end": {"line": 2, "col": 22, "offset": 40},
        "extra": {
            "message": "eval()/exec() is called on a value that is not a string literal.",
            "metadata": {
                "severity": "high",
                "confidence": "medium",
                "category": "code-injection",
                "why": "Evaluating dynamic input runs arbitrary code.",
                "fix": "Avoid eval/exec.",
            },
            "severity": "ERROR",
            "lines": "    return eval(expr)",
            "fingerprint": "requires login",
            "is_ignored": False,
        },
    }
    for key, value in over.items():
        if key in ("message", "metadata", "severity", "lines", "fix"):
            base["extra"][key] = value
        else:
            base[key] = value
    return base


def _parse(results, errors=()) -> list[ToolFinding]:
    data = {"version": "1.99.0", "results": results, "errors": list(errors), "paths": {}}
    return ADAPTER.parse(json.dumps(data).encode())


# --- adapter shape -------------------------------------------------------------


def test_adapter_identity():
    assert ADAPTER.name == "semgrep"
    assert ADAPTER.uses_rules is True
    assert ADAPTER.ok_exit_codes == frozenset({0, 1})
    assert ADAPTER.mask_paths == ()
    assert ADAPTER.image(_settings()) == "semgrep/semgrep:1.99.0"
    assert ADAPTER.image(_settings(semgrep_image="example/sg:1")) == "example/sg:1"


def test_env_gives_writable_home():
    # Semgrep writes ~/.semgrep/settings.yml on start; the root fs is read-only and the
    # image has no HOME for uid 65534 (crash: "Read-only file system: '/.semgrep'").
    assert dict(ADAPTER.env) == {"HOME": "/tmp"}
    with pytest.raises(TypeError):
        ADAPTER.env["HOME"] = "/"  # type: ignore[index]


def test_spec_args_exact():
    assert ADAPTER.spec_args(_settings()) == [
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
    ]


def test_spec_args_security_properties():
    args = ADAPTER.spec_args(_settings())
    # Only our rules: exactly one --config, pointing at the read-only rules mount.
    assert args.count("--config") == 1
    assert args[args.index("--config") + 1] == "/rules"
    assert args[args.index("--metrics") + 1] == "off"
    assert "--disable-version-check" in args
    # Repo-controlled suppression is off: .semgrepignore, .gitignore, nosemgrep comments.
    assert "--x-ignore-semgrepignore-files" in args
    assert "--no-git-ignore" in args
    assert "--disable-nosem" in args
    for flag in ("--enable-nosem", "--use-git-ignore", "--project-root", "--include",
                 "--baseline-commit", "--exclude-rule", "--severity", "-f", "-c"):
        assert flag not in args
    excludes = [args[i + 1] for i, a in enumerate(args) if a == "--exclude"]
    assert excludes == ["node_modules", "vendor", "dist", "build", ".git", "*.min.js"]
    assert args[-1] == "/src"
    assert args.count("/src") == 1


def test_spec_args_extra_rules_dir_not_used_yet():
    # Deferred: extra_semgrep_rules_dir needs a second mount in the runner.
    args = ADAPTER.spec_args(_settings(extra_semgrep_rules_dir="/somewhere"))
    assert args == ADAPTER.spec_args(_settings())


def test_spec_args_is_fresh_list():
    a = ADAPTER.spec_args(_settings())
    a.append("x")
    assert "x" not in ADAPTER.spec_args(_settings())


# --- parse: recorded real output ---------------------------------------------------


def test_sample_is_real_semgrep_output():
    data = json.loads(SAMPLE.read_bytes())
    assert data["version"] == "1.99.0"
    assert {r["check_id"] for r in data["results"]} == {
        "rules.semgrep.codeguard.python.eval-exec",
        "rules.semgrep.codeguard.javascript.innerhtml-assignment",
        "rules.semgrep.codeguard.python.pickle-loads",
        "rules.semgrep.codeguard.php.unserialize-user-input",
    }


def test_parse_recorded_sample():
    findings = ADAPTER.parse(SAMPLE.read_bytes())
    assert len(findings) == 4
    by_rule = {f.rule_id: f for f in findings}
    assert set(by_rule) == {
        "codeguard.python.eval-exec",
        "codeguard.javascript.innerhtml-assignment",
        "codeguard.python.pickle-loads",
        "codeguard.php.unserialize-user-input",
    }

    e = by_rule["codeguard.python.eval-exec"]
    assert e.tool == "semgrep"
    assert e.title == "eval-exec"
    assert e.path == "vuln/py_eval.py"
    assert (e.start_line, e.end_line) == (2, 2)
    assert e.severity == "high"
    assert e.confidence == "medium"
    assert e.description == "eval()/exec() is called on a value that is not a string literal."
    assert e.why.startswith("Evaluating dynamic input runs arbitrary Python code")
    assert e.suggested_fix is not None and e.suggested_fix.startswith("Avoid eval/exec.")
    assert e.snippet == "    return eval(expr)"

    h = by_rule["codeguard.javascript.innerhtml-assignment"]
    assert h.path == "vuln/js_innerhtml.js"
    assert h.severity == "medium"
    assert h.snippet == '  el.innerHTML = "<b>" + name + "</b>";'

    p = by_rule["codeguard.python.pickle-loads"]
    assert (p.path, p.start_line, p.severity) == ("vuln/py_pickle.py", 5, "medium")

    u = by_rule["codeguard.php.unserialize-user-input"]
    assert (u.path, u.severity, u.confidence) == ("vuln/php_unserialize.php", "critical", "high")


# --- parse: fields -------------------------------------------------------------------


def test_rule_id_strips_config_path_prefix():
    [f] = _parse([_result(check_id="rules.semgrep.codeguard.php.eval")])
    assert f.rule_id == "codeguard.php.eval"
    assert f.title == "eval"
    [f] = _parse([_result(check_id="codeguard.python.pickle-loads")])
    assert f.rule_id == "codeguard.python.pickle-loads"
    assert f.title == "pickle-loads"


def test_rule_id_without_codeguard_segment_kept_whole():
    [f] = _parse([_result(check_id="extra.rules.my-rule")])
    assert f.rule_id == "extra.rules.my-rule"
    assert f.title == "my-rule"
    # "codeguard." must start a dotted segment.
    [f] = _parse([_result(check_id="x.notcodeguard.y")])
    assert f.rule_id == "x.notcodeguard.y"


@pytest.mark.parametrize("bad", [None, "", 5, ["a"]])
def test_missing_check_id_is_unknown(bad):
    [f] = _parse([_result(check_id=bad)])
    assert f.rule_id == "unknown"
    assert f.title == "unknown"


def test_rule_id_and_title_bounded():
    [f] = _parse([_result(check_id="codeguard." + "a" * 3000)])
    assert len(f.rule_id) <= 200
    assert len(f.title) <= 512


@pytest.mark.parametrize(
    ("meta", "native", "expected"),
    [
        ("critical", "INFO", "critical"),
        ("HIGH", "INFO", "high"),
        (" low ", "ERROR", "low"),
        ("info", "ERROR", "info"),
        (None, "ERROR", "high"),
        (None, "WARNING", "medium"),
        (None, "INFO", "low"),
        ("bogus", "ERROR", "high"),
        (None, "error", "high"),
        (None, "bogus", "medium"),
        (None, None, "medium"),
        (5, 7, "medium"),
    ],
)
def test_severity_metadata_then_native_fallback(meta, native, expected):
    metadata = {} if meta is None else {"severity": meta}
    [f] = _parse([_result(metadata=metadata, severity=native)])
    assert f.severity == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("high", "high"), ("LOW", "low"), ("Medium", "medium"), ("bogus", "medium"),
     (None, "medium"), (3, "medium")],
)
def test_confidence_normalised(value, expected):
    [f] = _parse([_result(metadata={"confidence": value})])
    assert f.confidence == expected


def test_missing_metadata_uses_generic_why_and_no_fix():
    [f] = _parse([_result(metadata=None)])
    assert f.why == GENERIC_WHY
    assert f.suggested_fix is None
    assert f.confidence == "medium"
    assert f.severity == "high"  # from native ERROR


def test_extra_fix_preferred_over_metadata_fix():
    [f] = _parse([_result(fix="yaml.safe_load(data)")])
    assert f.suggested_fix == "yaml.safe_load(data)"
    [f] = _parse([_result(fix="")])
    assert f.suggested_fix == "Avoid eval/exec."
    [f] = _parse([_result(fix=5)])
    assert f.suggested_fix == "Avoid eval/exec."


def test_extra_not_a_dict():
    [f] = _parse([_result(extra="x")])
    assert f.description == ""
    assert f.severity == "medium"
    assert f.snippet == ""
    assert f.why == GENERIC_WHY


def test_text_fields_bounded_and_cleaned():
    [f] = _parse([
        _result(
            message="m\x00" + "x" * 5000,
            lines="a\x00b",
            metadata={"why": "w" * 5000, "fix": "f" * 5000},
        )
    ])
    assert len(f.description) <= 2000 and "\x00" not in f.description
    assert len(f.why) <= 2000
    assert f.suggested_fix is not None and len(f.suggested_fix) <= 2000
    assert f.snippet == "ab"


# --- parse: snippet ---------------------------------------------------------------------


@pytest.mark.parametrize("lines", ["requires login", " requires login\n", None, 5, ""])
def test_unusable_lines_give_empty_snippet(lines):
    # The runner re-slices the snippet from the snapshot when it is empty.
    [f] = _parse([_result(lines=lines)])
    assert f.snippet == ""
    assert f.rule_id == "codeguard.python.eval-exec"
    assert (f.start_line, f.end_line) == (2, 2)


def test_snippet_multiline_crlf_normalised():
    [f] = _parse([_result(lines="a = 1\r\nb = eval(x)\r\n")])
    assert f.snippet == "a = 1\nb = eval(x)"


def test_snippet_bounded():
    [f] = _parse([_result(lines="x" * 5000)])
    assert len(f.snippet) == 2000


# --- parse: paths and lines -------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["/etc/passwd", "../x", "/src/../etc/passwd", "C:/x", "", None, 5]
)
def test_unsafe_path_dropped(bad):
    assert [f.path for f in _parse([_result(path=bad), _result(path="/src/ok.py")])] == [
        "ok.py"
    ]
    assert _parse([_result(path=bad)]) == []


def test_src_prefix_stripped_and_backslashes_normalised():
    [f] = _parse([_result(path="/src" + BS + "app" + BS + "a.py")])
    assert f.path == "app/a.py"
    [f] = _parse([_result(path="web/x.js")])
    assert f.path == "web/x.js"


@pytest.mark.parametrize("bad", [0, -1, None, "3", True, 2.5])
def test_bad_start_line_dropped(bad):
    assert _parse([_result(start={"line": bad})]) == []


@pytest.mark.parametrize("bad", [None, "x", 3, []])
def test_start_not_object_dropped(bad):
    assert _parse([_result(start=bad)]) == []


def test_end_before_start_clamped_and_missing_end_uses_start():
    [f] = _parse([_result(start={"line": 5}, end={"line": 2})])
    assert (f.start_line, f.end_line) == (5, 5)
    [f] = _parse([_result(start={"line": 4}, end=None)])
    assert (f.start_line, f.end_line) == (4, 4)
    [f] = _parse([_result(start={"line": 4}, end={"line": 9})])
    assert (f.start_line, f.end_line) == (4, 9)


def test_non_object_results_skipped():
    findings = _parse([1, "x", None, [], _result()])
    assert len(findings) == 1


# --- parse: errors[] / empty / invalid --------------------------------------------------


def _raw(results=(), errors=(), paths=None) -> bytes:
    data = {"version": "1.99.0", "results": list(results), "errors": list(errors),
            "paths": {} if paths is None else paths}
    return json.dumps(data).encode()


_PARTIAL = {
    "code": 3,
    "level": "warn",
    "type": ["PartialParsing", [{"path": "/src/a.py"}]],
    "message": "Syntax error at line /src/a.py:1: SECRET-ERROR-MARKER",
    "path": "/src/a.py",
}


def test_errors_never_stored_but_counted_as_scan_gaps():
    # Deliberate change (final review I1): errors[] used to be ignored outright, so an
    # unparseable or timed-out file looked like a clean scan. Its text is still never
    # stored; only the count of affected files is reported (scan_gaps).
    findings = _parse([_result()], errors=[_PARTIAL])
    assert len(findings) == 1
    for value in findings[0].__dict__.values():
        assert "SECRET-ERROR-MARKER" not in str(value)
    assert _parse([], errors=[_PARTIAL]) == []
    assert ADAPTER.scan_gaps(_raw([_result()], [_PARTIAL])) == 1


def test_scan_gaps_counts_distinct_files_and_pathless_errors():
    timeout = {"code": 2, "level": "warn", "type": ["Timeout"], "message": "x",
               "path": "/src/b.js"}
    same_file = {**_PARTIAL, "type": ["Timeout"]}
    pathless = {"code": 2, "level": "error", "type": ["OutOfMemory"], "message": "oom"}
    assert ADAPTER.scan_gaps(_raw(errors=[_PARTIAL, same_file, timeout, pathless])) == 3


def test_scan_gaps_counts_unexpected_skips_only():
    skipped = [
        {"path": "/src/big.py", "reason": "exceeded_size_limit"},
        {"path": "/src/a.py", "reason": "analysis_failed_parser_or_internal_error"},
        {"path": "/src/node_modules/x.js", "reason": "cli_exclude_flags_match"},
        {"path": "/src/.git/config", "reason": "always_skipped"},
        {"path": "/src/README.md", "reason": "wrong_language"},
        {"path": "/src/c.py", "reason": "irrelevant_rule"},
        {"path": "/src/d.min.js", "reason": "minified"},
        "junk",
    ]
    raw = _raw(errors=[_PARTIAL], paths={"scanned": [], "skipped": skipped})
    # a.py appears in both errors[] and skipped: counted once.
    assert ADAPTER.scan_gaps(raw) == 3


@pytest.mark.parametrize(
    "raw",
    [
        b'{"results": [], "errors": []}',
        b'{"results": [], "errors": [], "paths": {"scanned": ["/src/a.py"]}}',
        b'{"results": [], "errors": "x", "paths": {"skipped": "y"}}',
        b'{"results": [], "paths": []}',
    ],
)
def test_scan_gaps_zero_for_clean_or_odd_output(raw):
    assert ADAPTER.scan_gaps(raw) == 0


def test_scan_gaps_on_real_sample_is_zero():
    raw = (Path(__file__).parent / "samples" / "semgrep.json").read_bytes()
    assert ADAPTER.scan_gaps(raw) == 0


def test_clean_output_is_no_findings():
    assert ADAPTER.parse(b'{"results": [], "errors": []}') == []
    assert ADAPTER.parse(b'{"version": "1.99.0", "results": [], "errors": []}\n') == []


# Empty stdout means semgrep failed (a clean run prints a JSON object): never "no findings".
@pytest.mark.parametrize(
    "raw",
    [
        b"", b"   \n", b"null", b"{not json", b"[1,", b"\xff\xfe", b"[]", b'"x"', b"3",
        b"{}", b'{"errors": []}', b'{"results": null}', b'{"results": {}}',
        b'{"results": "x"}',
    ],
)
def test_invalid_output_raises(raw):
    with pytest.raises(ValueError):
        ADAPTER.parse(raw)
