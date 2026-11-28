import json
import re
import tomllib
from pathlib import Path

import pytest

from app.config import Settings
from app.review.tools.gitleaks import ADAPTER
from app.review.tools.types import ToolFinding

BS = chr(92)
SAMPLE = Path(__file__).parent / "samples" / "gitleaks.json"
RULES = Path(__file__).resolve().parents[3] / "rules" / "gitleaks.toml"
WHY = (
    "Committed secrets can be extracted from the repository by anyone with read access "
    "and must be rotated."
)
FIX = (
    "Remove the secret from the code, rotate it, and load it from the environment "
    "or a secret manager."
)
FAKE_SECRET = "q8Vb3Kz9Lm2Xp7Rt4Nw6Yc1Hd5Fg0Js8Ua3Ie2Ok"


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _leak(**over) -> dict:
    base = {
        "Description": "Detected a Generic API Key",
        "StartLine": 3,
        "EndLine": 3,
        "StartColumn": 2,
        "Match": 'key = "' + FAKE_SECRET + '"',
        "Secret": FAKE_SECRET,
        "File": "/src/app/settings.py",
        "RuleID": "generic-api-key",
        "Fingerprint": "/src/app/settings.py:generic-api-key:3",
        "Entropy": 5.1,
    }
    base.update(over)
    return base


def _parse(items) -> list[ToolFinding]:
    return ADAPTER.parse(json.dumps(items).encode())


# --- adapter shape -------------------------------------------------------------


def test_adapter_identity():
    assert ADAPTER.name == "gitleaks"
    assert ADAPTER.uses_rules is True
    assert ADAPTER.ok_exit_codes == frozenset({0, 1})
    assert ADAPTER.mask_paths == (".gitleaksignore",)
    assert ADAPTER.image(_settings()) == "zricethezav/gitleaks:v8.21.2"
    assert ADAPTER.image(_settings(gitleaks_image="example/gl:1")) == "example/gl:1"


def test_spec_args_exact():
    assert ADAPTER.spec_args(_settings()) == [
        "dir", "/src",
        "--no-banner",
        "--redact",
        "--ignore-gitleaks-allow",
        "--exit-code", "1",
        "--config", "/rules/gitleaks.toml",
        "--report-format", "json",
        "--report-path", "/dev/stdout",
        "--max-target-megabytes", "1",
        "--gitleaks-ignore-path", "/rules/empty",
    ]


def test_spec_args_security_properties():
    args = ADAPTER.spec_args(_settings())
    i = args.index("--config")
    assert args[i + 1] == "/rules/gitleaks.toml"
    assert "--redact" in args
    # v8.21.2 `dir` rejects --no-git (exit 126); `dir` never reads git history anyway.
    assert "--no-git" not in args
    assert args[:2] == ["dir", "/src"]
    paths = [a for a in args if a.startswith("/")]
    assert paths == ["/src", "/rules/gitleaks.toml", "/dev/stdout", "/rules/empty"]
    # The ignore file comes from our (empty) rules mount, never the working dir or repo.
    i = args.index("--gitleaks-ignore-path")
    assert args[i + 1] == "/rules/empty"
    assert args.count("--gitleaks-ignore-path") == 1
    # The only scan target is /src: no other repo path, no -c/-i/-b overrides.
    for flag in ("-c", "-i", "-b", "--baseline-path", "--follow-symlinks"):
        assert flag not in args


def test_spec_args_is_fresh_list():
    a = ADAPTER.spec_args(_settings())
    a.append("x")
    assert "x" not in ADAPTER.spec_args(_settings())


# --- parse: recorded real output ---------------------------------------------------


def test_sample_contains_no_raw_secret():
    raw = SAMPLE.read_bytes()
    assert FAKE_SECRET.encode() not in raw
    assert b"AKIAZ7Q2" not in raw


def test_parse_recorded_sample():
    findings = ADAPTER.parse(SAMPLE.read_bytes())
    assert len(findings) == 2
    by_rule = {f.rule_id: f for f in findings}
    assert set(by_rule) == {"generic-api-key", "aws-access-token"}

    g = by_rule["generic-api-key"]
    assert g.tool == "gitleaks"
    assert g.path == "app/settings.py"
    assert (g.start_line, g.end_line) == (3, 3)
    assert g.severity == "high"
    assert g.confidence == "medium"
    assert g.title == (
        "Possible secret: Detected a Generic API Key, potentially exposing access to "
        "various services and sensitive operations."
    )
    assert g.description.startswith("Detected a Generic API Key")
    assert g.why == WHY
    assert g.suggested_fix == FIX
    assert "***REDACTED***" in g.snippet
    assert g.snippet == 'aws_secret_access_key = "***REDACTED***"'

    a = by_rule["aws-access-token"]
    assert a.path == "app/settings.py"
    assert (a.start_line, a.end_line) == (2, 2)
    assert "***REDACTED***" in a.snippet
    for f in findings:
        assert FAKE_SECRET not in f.snippet


# --- parse: secrets never stored ------------------------------------------------------


def test_secret_in_match_is_redacted():
    [f] = _parse([_leak()])
    assert FAKE_SECRET not in f.snippet
    assert f.snippet == 'key = "***REDACTED***"'
    for value in (f.title, f.description, f.why, f.rule_id, f.path):
        assert FAKE_SECRET not in value


def test_line_preferred_over_match_and_redacted():
    line = 'API_KEY = "' + FAKE_SECRET + '"  # prod'
    [f] = _parse([_leak(Line=line)])
    assert f.snippet == 'API_KEY = "***REDACTED***"  # prod'


def test_empty_line_falls_back_to_match():
    [f] = _parse([_leak(Line="")])
    assert f.snippet == 'key = "***REDACTED***"'


def test_secret_redacted_before_truncation():
    long_match = "x" * 1990 + FAKE_SECRET
    [f] = _parse([_leak(Match=long_match)])
    assert FAKE_SECRET[:10] not in f.snippet


def test_secret_with_backslash_is_redacted():
    secret = "ab" + BS + "cd" + BS + "ef0123456789"
    [f] = _parse([_leak(Secret=secret, Match="k = '" + secret + "'")])
    assert secret not in f.snippet
    assert f.snippet == "k = '***REDACTED***'"


@pytest.mark.parametrize("secret", ["", None, 5, ["x"], "MISSING"])
def test_no_usable_secret_gives_empty_snippet(secret):
    # Match contains the secret by construction: without a Secret to redact, store nothing.
    leak = _leak(Line="API_KEY = " + FAKE_SECRET)
    if secret == "MISSING":
        del leak["Secret"]
    else:
        leak["Secret"] = secret
    [f] = _parse([leak])
    assert f.snippet == ""
    assert f.rule_id == "generic-api-key"
    assert f.path == "app/settings.py"


# --- parse: paths and lines -------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["/etc/passwd", "../x", "/src/../etc/passwd", "C:/x", "", None, 5]
)
def test_unsafe_path_dropped(bad):
    assert _parse([_leak(File=bad), _leak(File="/src/ok.py")])[0].path == "ok.py"
    assert len(_parse([_leak(File=bad)])) == 0


def test_backslash_path_normalised():
    [f] = _parse([_leak(File="/src" + BS + "app" + BS + "a.py")])
    assert f.path == "app/a.py"


def test_end_line_before_start_is_clamped():
    [f] = _parse([_leak(StartLine=5, EndLine=2)])
    assert (f.start_line, f.end_line) == (5, 5)


def test_missing_end_line_uses_start():
    leak = _leak(StartLine=4)
    del leak["EndLine"]
    [f] = _parse([leak])
    assert (f.start_line, f.end_line) == (4, 4)


@pytest.mark.parametrize("bad", [0, -1, None, "3", True, 2.5])
def test_bad_start_line_dropped(bad):
    assert _parse([_leak(StartLine=bad)]) == []


def test_non_object_entries_skipped():
    findings = _parse([1, "x", None, [], _leak()])
    assert len(findings) == 1


def test_missing_rule_id_and_description():
    [f] = _parse([_leak(RuleID=None, Description=None)])
    assert f.rule_id == "unknown"
    assert f.title == "Possible secret: "
    assert f.description == ""


def test_title_bounded():
    [f] = _parse([_leak(Description="d" * 5000)])
    assert len(f.title) <= 512
    assert f.title.startswith("Possible secret: ddd")


def test_nul_cleaned_from_text_fields():
    [f] = _parse([_leak(Description="evil\x00x", Match="a\x00b", RuleID="r\x00x")])
    for value in (f.title, f.description, f.snippet, f.rule_id):
        assert "\x00" not in value


# --- parse: empty / invalid ---------------------------------------------------------------


def test_clean_output_is_no_findings():
    assert ADAPTER.parse(b"[]") == []
    assert ADAPTER.parse(b"[]\n") == []


# Empty stdout means gitleaks failed (a clean run always prints "[]"): never "no findings".
@pytest.mark.parametrize(
    "raw",
    [b"", b"   \n", b"null", b"{not json", b"[1,", b"\xff\xfe", b'{"a": 1}', b'"x"', b"3"],
)
def test_invalid_output_raises(raw):
    with pytest.raises(ValueError):
        ADAPTER.parse(raw)


# --- rules/gitleaks.toml ------------------------------------------------------------------


def _config() -> dict:
    with RULES.open("rb") as fh:
        return tomllib.load(fh)


def test_config_extends_default_ruleset():
    assert _config()["extend"]["useDefault"] is True


def test_config_defines_no_custom_rules():
    assert "rules" not in _config()


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/x/y.js",
        "/src/node_modules/x/y.js",
        "web/node_modules/a.js",
        "vendor/lib/a.php",
        "dist/app.js",
        "build/out.js",
        ".git/config",
        "package-lock.json",
        "web/package-lock.json",
        "composer.lock",
        "yarn.lock",
        "poetry.lock",
        "static/app.min.js",
    ],
)
def test_config_allowlists_paths(path):
    patterns = _config()["allowlist"]["paths"]
    assert any(re.search(p, path) for p in patterns)


@pytest.mark.parametrize(
    "path",
    [
        "app/settings.py",
        "my_node_modules_helper.py",
        "rebuild/x.py",
        "src/distance.py",
        "app.min.jsx",
        "package-lock.json.bak",
        "git/config",
    ],
)
def test_config_does_not_allowlist_source(path):
    patterns = _config()["allowlist"]["paths"]
    assert not any(re.search(p, path) for p in patterns)


def test_config_regexes_have_literal_backslashes():
    patterns = _config()["allowlist"]["paths"]
    assert "(^|/)" + BS + ".git/" in patterns
    assert BS + ".min" + BS + ".js$" in patterns
