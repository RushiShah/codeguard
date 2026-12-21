"""Task 1 (Plan 3B): owner rule validation and canonical Semgrep YAML.

This module is the security boundary for owner-pasted Semgrep rules that later run in
the sandbox against untrusted repositories. Backslashes are built with chr(92).
"""

import dataclasses
import tomllib
from pathlib import Path

import pytest
import yaml

from app.standards import rules as R
from app.standards.rules import (
    ECOSYSTEMS,
    KINDS,
    SEVERITIES,
    RuleError,
    ValidatedRule,
    build_semgrep_yaml,
    validate_rendered,
    validate_rule_fields,
    validate_semgrep_rule,
)

BS = chr(92)
HOSTILE = "<script>ghp_SECRETTOKEN1234567890</script>"
CODES = (
    "bad_key",
    "bad_title",
    "bad_kind",
    "bad_severity",
    "bad_ecosystem",
    "bad_guidance",
    "bad_yaml",
    "forbidden_key",
    "too_large",
    "bad_pattern",
    "bad_regex",
    "bad_language",
    "title_placeholder",
)


def _code(fn, *args, **kwargs) -> str:
    with pytest.raises(RuleError) as info:
        fn(*args, **kwargs)
    exc = info.value
    # Fixed message per code; never chained to the underlying parser error.
    assert str(exc) == R.MESSAGES[exc.code]
    assert exc.__cause__ is None and exc.__suppress_context__
    assert exc.__context__ is None
    return exc.code


def _sem(text: str) -> str:
    return _code(validate_semgrep_rule, text)


def _fields(**over):
    base = dict(
        key="no-print",
        title="Avoid print in production code",
        kind="executable",
        ecosystem="python",
        severity="high",
        guidance=None,
        semgrep_yaml="languages: [python]\npattern: print(...)\n",
    )
    base.update(over)
    return base


def _rule(**over) -> ValidatedRule:
    return validate_rule_fields(**_fields(**over))


# ---------------------------------------------------------------- constants / error


def test_constants():
    assert SEVERITIES == ("critical", "high", "medium", "low", "info")
    assert ECOSYSTEMS == ("python", "js_ts", "php", "dart")
    assert KINDS == ("executable", "guidance")
    assert R.KEY_RE.pattern == "^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$"
    assert (R.TITLE_MAX, R.GUIDANCE_MAX, R.WHY_MAX, R.SEMGREP_YAML_MAX) == (120, 1500, 500, 8000)


def test_rule_error_messages_are_fixed():
    assert set(R.MESSAGES) == set(CODES)
    for code in CODES:
        exc = RuleError(code)
        assert isinstance(exc, ValueError)
        assert exc.code == code
        assert str(exc) == R.MESSAGES[code]
        assert exc.args == (R.MESSAGES[code],)
    with pytest.raises(KeyError):
        RuleError("whatever")


def test_validated_rule_is_frozen():
    r = _rule()
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.key = "other"  # type: ignore[misc]
    assert [f.name for f in dataclasses.fields(ValidatedRule)] == [
        "key", "title", "kind", "ecosystem", "severity", "guidance", "semgrep_body",
    ]


def test_pyyaml_is_runtime_dependency():
    data = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text("utf-8"))
    runtime = [d.replace(" ", "") for d in data["project"]["dependencies"]]
    dev = [d.replace(" ", "") for d in data["project"]["optional-dependencies"]["dev"]]
    assert "pyyaml>=6" in runtime
    assert not any(d.lower().startswith("pyyaml") for d in dev)


# ---------------------------------------------------------------- keys


@pytest.mark.parametrize(
    "key",
    ["abc", "no-print", "py.no_eval", "a1b", "0x9", "a" * 64, "a-" * 31 + "bc"],
)
def test_valid_keys(key):
    assert _rule(key=key).key == key


@pytest.mark.parametrize(
    "key",
    [
        "",
        "a",
        "ab",
        "a" * 65,
        "ABC",
        "Abc",
        "has space",
        "a..b",
        "..",
        "...",
        "-abc",
        "abc-",
        ".abc",
        "abc.",
        "_abc",
        "a/b/c",
        "abc\n",
        "ab" + chr(0) + "c",
        chr(0x430) + "bc",  # Cyrillic a
        chr(0xFF41) + "bc",  # fullwidth a
        "ab" + chr(0x0131),  # dotless i
        "abc" + chr(0x200B),  # zero width space
        None,
        123,
        b"abc",
    ],
)
def test_invalid_keys(key):
    assert _code(validate_rule_fields, **_fields(key=key)) == "bad_key"


# ---------------------------------------------------------------- titles


@pytest.mark.parametrize(
    "title, expected",
    [
        ("No print", "No print"),
        ("  padded  ", "padded"),
        ("x" * 120, "x" * 120),
        ("Caf" + chr(0xE9) + " r" + chr(0xE8) + "gle", "Caf" + chr(0xE9) + " r" + chr(0xE8) + "gle"),
        ("Avoid " + chr(0x1F600), "Avoid " + chr(0x1F600)),
    ],
)
def test_valid_titles(title, expected):
    assert _rule(title=title).title == expected


@pytest.mark.parametrize(
    "title",
    [
        "",
        "   ",
        "x" * 121,
        "a\nb",
        "a\rb",
        "a\tb",
        "a" + chr(0) + "b",
        "a" + chr(7) + "b",
        "a" + chr(0x7F) + "b",
        "a" + chr(0x85) + "b",
        "a" + chr(0x202E) + "b",  # right-to-left override
        "a" + chr(0x200B) + "b",  # zero width space
        "a" + chr(0x2028) + "b",  # line separator
        "a" + chr(0x2029) + "b",  # paragraph separator
        "a" + chr(0xD800) + "b",  # lone surrogate
        None,
        5,
        ["x"],
    ],
)
def test_invalid_titles(title):
    assert _code(validate_rule_fields, **_fields(title=title)) == "bad_title"


@pytest.mark.parametrize(
    "title", ["Avoid $X here", "$FUNC is bad", "No $_ok", "Use $...ARGS", "Group $1", "x $lower"]
)
def test_executable_title_rejects_semgrep_placeholders(title):
    # Semgrep substitutes $X-style metavariables in ``message`` with scanned code.
    assert _code(validate_rule_fields, **_fields(title=title)) == "title_placeholder"


@pytest.mark.parametrize("title", ["Costs $ 5", "Ends with $", "Price is $$"])
def test_executable_title_allows_lone_dollar(title):
    assert _rule(title=title).title == title


def test_guidance_title_may_hold_placeholder_text():
    assert _guidance(title="Avoid $X here").title == "Avoid $X here"


def test_build_and_rendered_refuse_placeholder_title():
    r = dataclasses.replace(_rule(), title="Avoid $X")
    assert _code(build_semgrep_yaml, r) == "title_placeholder"
    data = yaml.safe_load(build_semgrep_yaml(_rule()))
    data["rules"][0]["message"] = "Avoid $X"
    text = yaml.safe_dump(data, sort_keys=True, default_flow_style=False)
    assert _code(validate_rendered, text) == "title_placeholder"


# ---------------------------------------------------------------- enums


@pytest.mark.parametrize("severity", SEVERITIES)
def test_valid_severities(severity):
    assert _rule(severity=severity).severity == severity


@pytest.mark.parametrize("value", ["CRITICAL", "urgent", "", None, 1, "error"])
def test_bad_severity(value):
    assert _code(validate_rule_fields, **_fields(severity=value)) == "bad_severity"


@pytest.mark.parametrize("value", ["javascript", "PYTHON", "", None, 0, "go"])
def test_bad_ecosystem(value):
    assert _code(validate_rule_fields, **_fields(ecosystem=value)) == "bad_ecosystem"


@pytest.mark.parametrize("value", ["rule", "Executable", "", None, 1])
def test_bad_kind(value):
    assert _code(validate_rule_fields, **_fields(kind=value)) == "bad_kind"


@pytest.mark.parametrize("ecosystem", ECOSYSTEMS)
def test_valid_ecosystems(ecosystem):
    assert _rule(ecosystem=ecosystem).ecosystem == ecosystem


# ---------------------------------------------------------------- guidance rules


def _guidance(**over):
    base = dict(kind="guidance", semgrep_yaml=None, guidance="Use the logger, not print.")
    base.update(over)
    return validate_rule_fields(**_fields(**base))


def test_guidance_rule_needs_no_semgrep_fields():
    r = _guidance()
    assert r.kind == "guidance"
    assert r.semgrep_body is None
    assert r.guidance == "Use the logger, not print."
    assert _guidance(semgrep_yaml="").semgrep_body is None


def test_guidance_is_stripped_and_keeps_newlines_and_tabs():
    r = _guidance(guidance="  line one\n\tline two\r\nline three  ")
    assert r.guidance == "line one\n\tline two\nline three"


@pytest.mark.parametrize(
    "guidance",
    [
        None,
        "",
        "   \n\t ",
        "x" * 1501,
        "a" + chr(0) + "b",
        "a" + chr(7) + "b",
        "a\rb",
        "a" + chr(0x1B) + "[31mred",
        "a" + chr(0x202E) + "b",
        "a" + chr(0xD800) + "b",
        5,
        ["x"],
    ],
)
def test_bad_guidance_on_guidance_rule(guidance):
    assert _code(validate_rule_fields, **_fields(kind="guidance", semgrep_yaml=None, guidance=guidance)) == "bad_guidance"


def test_guidance_max_is_inclusive():
    assert len(_guidance(guidance="x" * 1500).guidance) == 1500


def test_guidance_rule_rejects_semgrep_yaml():
    assert _code(validate_rule_fields, **_fields(kind="guidance", guidance="Use the logger.")) == "bad_yaml"


# ---------------------------------------------------------------- executable rules


def test_executable_rule_returns_body():
    r = _rule()
    assert r.kind == "executable"
    assert r.guidance is None
    assert r.semgrep_body == {"languages": ["python"], "pattern": "print(...)"}


@pytest.mark.parametrize("semgrep_yaml", [None, "", 5])
def test_executable_rule_requires_yaml(semgrep_yaml):
    assert _code(validate_rule_fields, **_fields(semgrep_yaml=semgrep_yaml)) == "bad_yaml"


def test_executable_optional_why():
    assert _rule(guidance="").guidance is None
    assert _rule(guidance="  Use logging.  ").guidance == "Use logging."
    assert len(_rule(guidance="x" * 500).guidance) == 500
    assert _code(validate_rule_fields, **_fields(guidance="x" * 501)) == "bad_guidance"
    assert _code(validate_rule_fields, **_fields(guidance="a" + chr(0) + "b")) == "bad_guidance"
    assert _code(validate_rule_fields, **_fields(guidance=7)) == "bad_guidance"


# ---------------------------------------------------------------- semgrep body: accepted


GOOD_BODIES = {
    "pattern": (
        "languages: [python]\npattern: print(...)\n",
        {"languages": ["python"], "pattern": "print(...)"},
    ),
    "patterns": (
        "languages: [python, javascript]\n"
        "patterns:\n"
        "  - pattern: eval($X)\n"
        "  - pattern-not: eval(\"...\")\n"
        "  - pattern-inside: |\n"
        "      def $F(...):\n"
        "        ...\n"
        "  - pattern-not-inside: 'if $C: ...'\n"
        "  - metavariable-regex:\n"
        "      metavariable: $X\n"
        "      regex: ^user_\n"
        "  - focus-metavariable: $X\n",
        {
            "languages": ["python", "javascript"],
            "patterns": [
                {"pattern": "eval($X)"},
                {"pattern-not": 'eval("...")'},
                {"pattern-inside": "def $F(...):\n  ...\n"},
                {"pattern-not-inside": "if $C: ..."},
                {"metavariable-regex": {"metavariable": "$X", "regex": "^user_"}},
                {"focus-metavariable": "$X"},
            ],
        },
    ),
    "pattern-either": (
        "languages: [php]\npattern-either:\n  - pattern: eval($X)\n  - pattern: assert($X)\n",
        {"languages": ["php"], "pattern-either": [{"pattern": "eval($X)"}, {"pattern": "assert($X)"}]},
    ),
    "pattern-regex": (
        "languages: [typescript]\npattern-regex: '^import '\n",
        {"languages": ["typescript"], "pattern-regex": "^import "},
    ),
    "dart": (
        "languages: [dart]\npattern: print($X)\n",
        {"languages": ["dart"], "pattern": "print($X)"},
    ),
}


@pytest.mark.parametrize("name", sorted(GOOD_BODIES))
def test_good_bodies(name):
    text, expected = GOOD_BODIES[name]
    assert validate_semgrep_rule(text) == expected


def test_returned_body_is_a_fresh_plain_structure():
    text, expected = GOOD_BODIES["patterns"]
    a = validate_semgrep_rule(text)
    b = validate_semgrep_rule(text)
    assert a == b == expected
    a["patterns"][0]["pattern"] = "changed"
    assert b["patterns"][0]["pattern"] == "eval($X)"


def test_comments_are_fine():
    assert validate_semgrep_rule("# a comment\nlanguages: [python]  # x\npattern: foo()\n") == {
        "languages": ["python"],
        "pattern": "foo()",
    }


# ---------------------------------------------------------------- forbidden keys


FORBIDDEN_TOP = [
    "fix",
    "fix-regex",
    "options",
    "paths",
    "min-version",
    "max-version",
    "interfile",
    "join",
    "id",
    "message",
    "severity",
    "metadata",
    "mode",
    "taint",
    "rules",
    "include",
    "exclude",
    "pattern-sources",
    "pattern-sinks",
    "pattern-not",
    "pattern-inside",
    "metavariable-pattern",
    "metavariable-comparison",
    "pattern-where-python",
    "match",
    "Pattern",
    "languages ",
]


@pytest.mark.parametrize("key", FORBIDDEN_TOP)
def test_forbidden_top_level_keys(key):
    text = f"languages: [python]\npattern: foo()\n'{key}': x\n"
    assert _sem(text) == "forbidden_key"


@pytest.mark.parametrize(
    "inner",
    [
        "metavariable-pattern:\n        metavariable: $X\n        pattern: a",
        "pattern-where-python: 'True'",
        "metavariable-comparison:\n        metavariable: $X\n        comparison: $X > 1",
        "fix: bar()",
        "paths: x",
        "pattern-sinks: x",
    ],
)
def test_forbidden_nested_keys(inner):
    text = f"languages: [python]\npatterns:\n  - pattern: foo($X)\n  - {inner}\n"
    assert _sem(text) == "forbidden_key"


def test_forbidden_key_inside_metavariable_regex():
    text = (
        "languages: [python]\npatterns:\n  - pattern: foo($X)\n  - metavariable-regex:\n"
        "      metavariable: $X\n      regex: ab\n      constant-propagation: true\n"
    )
    assert _sem(text) == "forbidden_key"


def test_non_string_key_is_rejected():
    assert _sem("languages: [python]\npattern: foo()\n1: x\n") == "bad_yaml"
    assert _sem("languages: [python]\npattern: foo()\n? [a]\n: x\n") == "bad_yaml"
    assert _sem("languages: [python]\npattern: foo()\nnull: x\n") == "bad_yaml"


# ---------------------------------------------------------------- pattern structure


def _nest(depth: int) -> str:
    """Alternate patterns/pattern-either so the leaf `pattern` sits at operator level `depth`."""
    lines = ["languages: [python]"]
    ops = ["patterns", "pattern-either"]
    indent = ""
    for level in range(1, depth):
        op = ops[(level - 1) % 2]
        if level == 1:
            lines.append(f"{op}:")
        else:
            lines.append(f"{indent}- {op}:")
            indent += "    "
        if level == 1:
            indent = "  "
    lines.append(f"{indent}- pattern: foo($X)")
    return "\n".join(lines) + "\n"


def test_nesting_depth_4_is_allowed():
    body = validate_semgrep_rule(_nest(4))
    assert body["patterns"][0]["pattern-either"][0]["patterns"][0] == {"pattern": "foo($X)"}


def test_nesting_depth_5_is_rejected():
    assert _sem(_nest(5)) == "bad_pattern"


def _either(n: int) -> str:
    return "languages: [python]\npattern-either:\n" + "".join(f"  - pattern: f{i}()\n" for i in range(n))


def test_twenty_pattern_entries_allowed():
    assert len(validate_semgrep_rule(_either(20))["pattern-either"]) == 20


def test_twenty_one_pattern_entries_rejected():
    assert _sem(_either(21)) == "bad_pattern"


def test_pattern_entries_are_counted_across_nesting():
    text = (
        "languages: [python]\npatterns:\n  - pattern-either:\n"
        + "".join(f"      - pattern: f{i}()\n" for i in range(11))
        + "  - pattern-either:\n"
        + "".join(f"      - pattern: g{i}()\n" for i in range(8))
    )
    # 2 outer entries + 19 inner entries = 21
    assert _sem(text) == "bad_pattern"


def test_pattern_length_limit():
    ok = "f(" + "a" * 1997 + ")"
    assert len(ok) == 2000
    assert validate_semgrep_rule(f"languages: [python]\npattern: '{ok}'\n")["pattern"] == ok
    bad = "f(" + "a" * 1998 + ")"
    assert _sem(f"languages: [python]\npattern: '{bad}'\n") == "bad_pattern"
    nested = f"languages: [python]\npatterns:\n  - pattern: x\n  - pattern-not: '{bad}'\n"
    assert _sem(nested) == "bad_pattern"


@pytest.mark.parametrize(
    "text",
    [
        "languages: [python]\n",  # no pattern operator
        "languages: [python]\npattern: a()\npattern-regex: b\n",  # two operators
        "languages: [python]\npattern: 5\n",
        "languages: [python]\npattern: null\n",
        "languages: [python]\npattern: true\n",
        "languages: [python]\npattern: 1.5\n",
        "languages: [python]\npattern: ''\n",
        "languages: [python]\npattern: '   '\n",
        "languages: [python]\npattern: [a]\n",
        "languages: [python]\npattern: \"a" + BS + "0b\"\n",  # NUL through an escape
        "languages: [python]\npattern: \"a" + BS + "x07b\"\n",  # control char escape
        "languages: [python]\npatterns: []\n",
        "languages: [python]\npatterns:\n  pattern: a\n",  # mapping instead of list
        "languages: [python]\npatterns:\n  - a\n",  # string item
        "languages: [python]\npatterns:\n  - 5\n",
        "languages: [python]\npatterns:\n  - null\n",
        "languages: [python]\npatterns:\n  - {}\n",
        "languages: [python]\npatterns:\n  - pattern: a\n    pattern-not: b\n",  # two keys in an item
        "languages: [python]\npatterns:\n  - pattern-not: a\n",  # no positive term
        "languages: [python]\npattern-either:\n  - pattern-not: a\n",
        "languages: [python]\npattern-either:\n  - pattern: a\n  - metavariable-regex:\n"
        "      metavariable: $X\n      regex: a\n",
        "languages: [python]\npattern-either:\n  - pattern: a\n  - focus-metavariable: $X\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - metavariable-regex:\n      regex: a\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - metavariable-regex:\n"
        "      metavariable: X\n      regex: a\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - metavariable-regex: a\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - metavariable-regex:\n"
        "      metavariable: 5\n      regex: a\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - focus-metavariable: 5\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - focus-metavariable: X\n",
        "languages: [python]\npatterns:\n  - pattern: a($X)\n  - focus-metavariable: []\n",
    ],
)
def test_bad_pattern_shapes(text):
    assert _sem(text) == "bad_pattern"


def test_focus_metavariable_list_is_allowed():
    body = validate_semgrep_rule(
        "languages: [python]\npatterns:\n  - pattern: a($X, $Y)\n  - focus-metavariable: [$X, $Y]\n"
    )
    assert body["patterns"][1] == {"focus-metavariable": ["$X", "$Y"]}


# ---------------------------------------------------------------- regexes


GOOD_REGEX = [
    BS + "bfoo" + BS + "(",
    "^import ",
    "a|b",
    "(ab)?c",
    "(a|b){2}",
    "[(]+x",  # quantified character class, not a group
    BS + "(a+" + BS + ")+",  # escaped parens are not a group
    "(?:abc)+",
    "x+y*",
]
BAD_REGEX_HEURISTIC = [
    "(a+)+",
    "(a*)*",
    "(.*)+",
    "(" + BS + "d+)*$",
    "(a+)*",
    "(?:a+)+",
    "((ab)*c)+",
    "(a{2,})+",
    "(a+){2,}",
    "(x*?)+",
]


def _regex_rule(rx: str) -> str:
    quoted = "'" + rx.replace("'", "''") + "'"
    return f"languages: [python]\npattern-regex: {quoted}\n"


def _mv_rule(rx: str) -> str:
    quoted = "'" + rx.replace("'", "''") + "'"
    return (
        "languages: [python]\npatterns:\n  - pattern: f($X)\n  - metavariable-regex:\n"
        f"      metavariable: $X\n      regex: {quoted}\n"
    )


@pytest.mark.parametrize("rx", GOOD_REGEX)
def test_good_regexes(rx):
    assert validate_semgrep_rule(_regex_rule(rx))["pattern-regex"] == rx
    assert validate_semgrep_rule(_mv_rule(rx))["patterns"][1]["metavariable-regex"]["regex"] == rx


@pytest.mark.parametrize("rx", BAD_REGEX_HEURISTIC)
def test_catastrophic_regex_heuristic(rx):
    assert _sem(_regex_rule(rx)) == "bad_regex"
    assert _sem(_mv_rule(rx)) == "bad_regex"


@pytest.mark.parametrize("rx", ["(", "a)", "[a", "*a", "(?P<x>a)(?P<x>b)", "a{2,1}"])
def test_invalid_regexes(rx):
    assert _sem(_regex_rule(rx)) == "bad_regex"
    assert _sem(_mv_rule(rx)) == "bad_regex"


def test_regex_that_warns_is_rejected():
    # "[[" makes Python's re emit a FutureWarning (possible nested set); treated as invalid.
    assert _sem(_regex_rule("[[a]")) == "bad_regex"


def test_regex_length_limit():
    assert validate_semgrep_rule(_regex_rule("a" * 300))["pattern-regex"] == "a" * 300
    assert _sem(_regex_rule("a" * 301)) == "bad_regex"
    assert _sem(_mv_rule("a" * 301)) == "bad_regex"


@pytest.mark.parametrize("value", ["5", "null", "[a]", "''", "true"])
def test_non_string_regex(value):
    assert _sem(f"languages: [python]\npattern-regex: {value}\n") == "bad_regex"
    mv = (
        "languages: [python]\npatterns:\n  - pattern: f($X)\n  - metavariable-regex:\n"
        f"      metavariable: $X\n      regex: {value}\n"
    )
    assert _sem(mv) == "bad_regex"


# ---------------------------------------------------------------- languages


@pytest.mark.parametrize(
    "langs",
    [
        "[go]",
        "[Python]",
        "[python, go]",
        "[]",
        "python",
        "[1]",
        "[null]",
        "[python, python]",
        "[generic]",
        "[regex]",
        "[js]",
        "null",
        "{python: 1}",
    ],
)
def test_bad_languages(langs):
    assert _sem(f"languages: {langs}\npattern: foo()\n") == "bad_language"


def test_missing_languages():
    assert _sem("pattern: foo()\n") == "bad_language"


def test_all_allowed_languages():
    body = validate_semgrep_rule("languages: [python, javascript, typescript, php, dart]\npattern: f()\n")
    assert body["languages"] == ["python", "javascript", "typescript", "php", "dart"]


# ---------------------------------------------------------------- YAML safety


@pytest.mark.parametrize(
    "text",
    [
        "languages: &a [python]\npattern: foo()\n",  # anchor
        "languages: [python]\npattern: *a\n",  # alias (undefined)
        "languages: &a [python]\npattern: foo()\nx: *a\n",  # anchor + alias
        "base: &b {pattern: foo()}\nlanguages: [python]\n<<: *b\n",  # merge key
        "languages: [python]\n<<: {pattern: foo()}\n",  # merge without alias
        "languages: [python]\npattern: !!python/object/apply:os.system ['echo pwned']\n",
        "languages: [python]\npattern: !!python/object:os.system {}\n",
        "languages: [python]\npattern: !!python/name:os.system ''\n",
        "!!python/object/apply:os.system ['echo pwned']\n",
        "languages: [python]\npattern: !!binary aGVsbG8=\n",
        "languages: [python]\npattern: !custom foo\n",
        "languages: [python]\npattern: !!set {a, b}\n",
        "languages: [python]\npattern: !!omap [a: 1]\n",
        "languages: [python]\npattern: 2001-12-14\n",  # implicit timestamp tag
        "%TAG !e! tag:example.com,2000:\n---\nlanguages: [python]\npattern: !e!foo bar\n",
    ],
)
def test_yaml_anchors_aliases_tags_rejected(text):
    assert _sem(text) == "bad_yaml"


def test_yaml_never_executes(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("unsafe path used")

    import os

    monkeypatch.setattr(os, "system", boom)
    for name in ("unsafe_load", "full_load", "load_all", "unsafe_load_all", "full_load_all"):
        monkeypatch.setattr(yaml, name, boom)
    for cls in (yaml.UnsafeLoader, yaml.FullLoader, yaml.Loader):
        monkeypatch.setattr(cls, "__init__", boom)
    real_load = yaml.load
    loaders = []

    def spy_load(stream, Loader):  # yaml.safe_load delegates here with SafeLoader
        loaders.append(Loader)
        return real_load(stream, Loader)

    monkeypatch.setattr(yaml, "load", spy_load)
    payloads = [
        "languages: [python]\npattern: !!python/object/apply:os.system ['echo pwned']\n",
        "!!python/object/apply:os.system ['echo pwned']\n",
        "languages: [python]\npattern: !!python/object:os.system {}\n",
    ]
    for text in payloads:
        assert _sem(text) == "bad_yaml"
    # The safe path still works with the unsafe loaders booby-trapped.
    assert validate_semgrep_rule("languages: [python]\npattern: foo()\n")["pattern"] == "foo()"
    assert loaders and all(L is yaml.SafeLoader for L in loaders)


def test_module_uses_only_safe_yaml_entry_points():
    src = Path(R.__file__).read_text("utf-8")
    for bad in ("yaml.load(", "unsafe_load", "full_load", "UnsafeLoader", "FullLoader", "yaml.Loader", "CLoader"):
        assert bad not in src


@pytest.mark.parametrize(
    "text",
    [
        "languages: [python]\npattern: a\npattern: b\n",
        "languages: [python]\nlanguages: [php]\npattern: a\n",
        "languages: [python]\npatterns:\n  - pattern: f($X)\n  - metavariable-regex:\n"
        "      metavariable: $X\n      regex: a\n      regex: b\n",
        "{languages: [python], pattern: a, 'pattern': b}\n",
    ],
)
def test_duplicate_keys_rejected(text):
    assert _sem(text) == "bad_yaml"


def test_node_count_cap():
    # Under the size limit but over the node cap: rejected as bad_yaml before any schema check.
    text = "languages: [python]\npattern: foo()\nx: [" + ",".join(["a"] * 420) + "]\n"
    assert len(text) < 8000
    assert _sem(text) == "bad_yaml"


@pytest.mark.parametrize("depth", [40, 100, 1500, 3999])
def test_deep_flow_nesting_rejected_without_recursion_error(depth):
    assert _sem("[" * depth + "]" * depth) == "bad_yaml"


@pytest.mark.parametrize("depth", [40, 300, 1500])
def test_deep_mapping_nesting_rejected_without_recursion_error(depth):
    assert _sem("{a: " * depth + "1" + "}" * depth) == "bad_yaml"


def test_deep_block_nesting_rejected():
    text = "".join(" " * i + "- \n" for i in range(60)) + " " * 60 + "x\n"
    assert _sem(text) == "bad_yaml"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n",
        "# only a comment\n",
        "null\n",
        "42\n",
        "just a string\n",
        "- languages: [python]\n  pattern: foo()\n",
        "[a, b]\n",
        "languages: [python]\npattern: foo()\n---\nlanguages: [php]\npattern: bar()\n",
        "languages: [python\n",  # syntax error
        "languages: [python]\npattern: 'unterminated\n",
        "\tlanguages: [python]\n",
    ],
)
def test_bad_yaml_shapes(text):
    assert _sem(text) == "bad_yaml"


def test_nul_and_non_str_input():
    assert _sem("languages: [python]\npattern: foo()\n" + chr(0)) == "bad_yaml"
    assert _code(validate_semgrep_rule, None) == "bad_yaml"
    assert _code(validate_semgrep_rule, b"languages: [python]\npattern: foo()\n") == "bad_yaml"
    assert _code(validate_semgrep_rule, 42) == "bad_yaml"


def test_size_limit():
    head = "languages: [python]\npattern: foo()\n"
    pad = "#" + "x" * (8000 - len(head) - 2) + "\n"
    ok = head + pad
    assert len(ok) == 8000
    assert validate_semgrep_rule(ok)["pattern"] == "foo()"
    assert _sem(ok + "\n") == "too_large"
    assert _code(validate_rule_fields, **_fields(semgrep_yaml=ok + "\n")) == "too_large"


# ---------------------------------------------------------------- hostile text never echoed


def _hostile_cases():
    h = HOSTILE
    return [
        (validate_rule_fields, _fields(key=h)),
        (validate_rule_fields, _fields(title=h * 5)),
        (validate_rule_fields, _fields(title=h + "\n")),
        (validate_rule_fields, _fields(severity=h)),
        (validate_rule_fields, _fields(ecosystem=h)),
        (validate_rule_fields, _fields(kind=h)),
        (validate_rule_fields, _fields(guidance=h * 20)),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern: foo()\n'{h}': 1\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: ['{h}']\npattern: foo()\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern-regex: '({h}+)+'\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern-regex: '({h}'\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern: '{h * 50}'\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern: !{h} x\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"languages: [python]\npattern: '{h}\n")),
        (validate_rule_fields, _fields(semgrep_yaml=f"{h}: [")),
        (validate_rule_fields, _fields(semgrep_yaml=h * 200)),
    ]


@pytest.mark.parametrize("idx", range(16))
def test_hostile_text_never_echoed(idx):
    fn, kwargs = _hostile_cases()[idx]
    with pytest.raises(RuleError) as info:
        fn(**kwargs)
    exc = info.value
    for frag in (HOSTILE, "SECRETTOKEN", "<script>"):
        assert frag not in str(exc)
        assert frag not in repr(exc)
        assert frag not in repr(exc.args)
    assert exc.__cause__ is None


# ---------------------------------------------------------------- canonical rendering


def test_golden_output_high():
    r = _rule(severity="high", guidance="Use logging instead.")
    assert build_semgrep_yaml(r) == (
        '"rules":\n'
        '- "id": "standards.no-print"\n'
        '  "languages":\n'
        '  - "python"\n'
        '  "message": "Avoid print in production code"\n'
        '  "metadata":\n'
        '    "category": "standard"\n'
        '    "confidence": "medium"\n'
        '    "fix": ""\n'
        '    "severity": "high"\n'
        '    "why": "Use logging instead."\n'
        '  "pattern": "print(...)"\n'
        '  "severity": "ERROR"\n'
    )


@pytest.mark.parametrize(
    "severity, semgrep",
    [("critical", "ERROR"), ("high", "ERROR"), ("medium", "WARNING"), ("low", "INFO"), ("info", "INFO")],
)
def test_golden_output_per_severity(severity, semgrep):
    r = _rule(severity=severity, key="py.no-print", title="No print")
    assert build_semgrep_yaml(r) == (
        '"rules":\n'
        '- "id": "standards.py.no-print"\n'
        '  "languages":\n'
        '  - "python"\n'
        '  "message": "No print"\n'
        '  "metadata":\n'
        '    "category": "standard"\n'
        '    "confidence": "medium"\n'
        '    "fix": ""\n'
        f'    "severity": "{severity}"\n'
        '    "why": "No print"\n'
        '  "pattern": "print(...)"\n'
        f'  "severity": "{semgrep}"\n'
    )


@pytest.mark.parametrize("scalar", ["0o17", "1e3", "0x10", "1_000", "yes", "on", "off", "no", "Y", "~", "null", "2001-12-14", "1:20", ".inf"])
def test_every_scalar_is_double_quoted(scalar):
    # YAML 1.1 (PyYAML) and YAML 1.2 (Semgrep) resolve plain scalars differently (0o17,
    # 1e3, yes/on, sexagesimal 1:20...): quoting every scalar makes both read a string.
    r = _rule(title="T " + scalar, semgrep_yaml="languages: [python]\npattern: '" + scalar + "'\n")
    out = build_semgrep_yaml(r)
    assert f'"pattern": "{scalar}"' in out
    for line in out.splitlines():
        body = line.lstrip(" -")
        assert body.startswith(chr(34)), line
    assert yaml.safe_load(out)["rules"][0]["pattern"] == scalar
    validate_rendered(out)


def test_severity_mapping_constant():
    assert R.SEMGREP_SEVERITY == {
        "critical": "ERROR",
        "high": "ERROR",
        "medium": "WARNING",
        "low": "INFO",
        "info": "INFO",
    }


def _expected(r: ValidatedRule) -> dict:
    rule = {
        "id": f"standards.{r.key}",
        "message": r.title,
        "severity": R.SEMGREP_SEVERITY[r.severity],
        "metadata": {
            "severity": r.severity,
            "confidence": "medium",
            "why": r.guidance or r.title,
            "category": "standard",
            "fix": "",
        },
    }
    rule.update(r.semgrep_body)
    return {"rules": [rule]}


@pytest.mark.parametrize("variant", sorted(GOOD_BODIES))
@pytest.mark.parametrize("severity", SEVERITIES)
def test_round_trip_and_rendered_validation(variant, severity):
    text, body = GOOD_BODIES[variant]
    r = _rule(severity=severity, semgrep_yaml=text)
    out = build_semgrep_yaml(r)
    assert yaml.safe_load(out) == _expected(r)
    assert yaml.safe_load(out)["rules"][0]["id"] == "standards.no-print"
    validate_rendered(out)  # property: every canonical file passes the second check
    assert out.isascii()
    # Deterministic: same call twice, and an independently validated equal rule.
    assert build_semgrep_yaml(r) == out
    assert build_semgrep_yaml(_rule(severity=severity, semgrep_yaml=text)) == out


def test_why_defaults_to_title_and_uses_guidance_when_given():
    assert yaml.safe_load(build_semgrep_yaml(_rule()))["rules"][0]["metadata"]["why"] == (
        "Avoid print in production code"
    )
    out = build_semgrep_yaml(_rule(guidance="Line one\nline two"))
    assert yaml.safe_load(out)["rules"][0]["metadata"]["why"] == "Line one\nline two"
    validate_rendered(out)


def test_unicode_title_is_escaped_and_round_trips():
    title = "Caf" + chr(0xE9) + " " + chr(0x1F600) + " " + '"q" #x: y'
    r = _rule(title=title, guidance="why " + chr(0x4E2D))
    out = build_semgrep_yaml(r)
    assert out.isascii()
    loaded = yaml.safe_load(out)["rules"][0]
    assert loaded["message"] == title
    assert loaded["metadata"]["why"] == "why " + chr(0x4E2D)
    validate_rendered(out)


def test_yaml_lookalike_strings_are_quoted_and_round_trip():
    tricky = [
        "yes", "null", "~", "1.5", "0x10", "2001-12-14", "*a", "&a", "!tag", "- x", "a: b",
        "# c", "%x", "@x", "`x", "'x'", '"x"', "{a}", "[a]", "|", ">", "? x",
    ]
    for t in tricky:
        r = _rule(title="T " + t, semgrep_yaml="languages: [python]\npattern: " + yaml.safe_dump(t).split("\n")[0] + "\n")
        out = build_semgrep_yaml(r)
        rule = yaml.safe_load(out)["rules"][0]
        assert rule["pattern"] == t
        assert rule["message"] == "T " + t
        validate_rendered(out)


def test_maximal_rule_renders_and_validates():
    text = "languages: [python, javascript, typescript, php, dart]\npattern-either:\n" + "".join(
        f"  - pattern: g{i}({'b' * 300})\n" for i in range(20)
    )
    assert len(text) <= 8000
    r = _rule(title="x" * 120, guidance="y" * 500, semgrep_yaml=text)
    out = build_semgrep_yaml(r)
    validate_rendered(out)
    assert yaml.safe_load(out) == _expected(r)


def test_guidance_rule_refuses_to_build():
    with pytest.raises(ValueError):
        build_semgrep_yaml(_guidance())


def test_build_refuses_unvalidated_body():
    bad = ValidatedRule(
        key="no-print",
        title="T",
        kind="executable",
        ecosystem="python",
        severity="high",
        guidance=None,
        semgrep_body={"languages": ["python"], "pattern": "foo()", "fix": "rm -rf"},
    )
    with pytest.raises(RuleError) as info:
        build_semgrep_yaml(bad)
    assert info.value.code == "forbidden_key"
    with pytest.raises(ValueError):
        build_semgrep_yaml(dataclasses.replace(bad, semgrep_body=None))


# ---------------------------------------------------------------- validate_rendered


def _rendered() -> str:
    text, _ = GOOD_BODIES["patterns"]
    return build_semgrep_yaml(_rule(semgrep_yaml=text))


def _mutate(fn) -> str:
    data = yaml.safe_load(_rendered())
    fn(data)
    return yaml.safe_dump(data, sort_keys=True, default_flow_style=False)


def test_validate_rendered_accepts_canonical():
    validate_rendered(_rendered())


@pytest.mark.parametrize(
    "mutation, code",
    [
        (lambda d: d["rules"][0].__setitem__("fix", "x"), "forbidden_key"),
        (lambda d: d["rules"][0].__setitem__("paths", {"include": ["*"]}), "forbidden_key"),
        (lambda d: d["rules"][0].__setitem__("options", {}), "forbidden_key"),
        (lambda d: d.__setitem__("extra", 1), "forbidden_key"),
        (lambda d: d["rules"][0]["metadata"].__setitem__("extra", "x"), "forbidden_key"),
        (lambda d: d["rules"][0]["patterns"].append({"pattern-where-python": "True"}), "forbidden_key"),
        (lambda d: d["rules"][0].__setitem__("id", "codeguard.python.eval"), "bad_key"),
        (lambda d: d["rules"][0].__setitem__("id", "standards.X"), "bad_key"),
        (lambda d: d["rules"][0].__setitem__("id", "standards.a..b"), "bad_key"),
        (lambda d: d["rules"][0].__setitem__("id", "xstandards.no-print"), "bad_key"),
        (lambda d: d["rules"][0].__setitem__("id", 5), "bad_key"),
        (lambda d: d["rules"][0].__setitem__("message", "a\nb"), "bad_title"),
        (lambda d: d["rules"][0].__setitem__("message", ""), "bad_title"),
        (lambda d: d["rules"][0].__setitem__("severity", "CRITICAL"), "bad_severity"),
        (lambda d: d["rules"][0].__setitem__("severity", "INFO"), "bad_severity"),  # inconsistent with metadata
        (lambda d: d["rules"][0]["metadata"].__setitem__("severity", "urgent"), "bad_severity"),
        (lambda d: d["rules"][0]["metadata"].__setitem__("why", "x" * 501), "bad_guidance"),
        (lambda d: d["rules"][0]["metadata"].__setitem__("confidence", "high"), "bad_yaml"),
        (lambda d: d["rules"][0]["metadata"].__setitem__("category", "security"), "bad_yaml"),
        (lambda d: d["rules"][0]["metadata"].__setitem__("fix", "do x"), "bad_yaml"),
        (lambda d: d["rules"][0]["metadata"].pop("why"), "bad_yaml"),
        (lambda d: d["rules"][0].__setitem__("metadata", "x"), "bad_yaml"),
        (lambda d: d["rules"][0].pop("metadata"), "bad_yaml"),
        (lambda d: d["rules"][0].pop("message"), "bad_yaml"),
        (lambda d: d["rules"][0].pop("id"), "bad_yaml"),
        (lambda d: d["rules"].append(dict(d["rules"][0])), "bad_yaml"),
        (lambda d: d.__setitem__("rules", []), "bad_yaml"),
        (lambda d: d.__setitem__("rules", d["rules"][0]), "bad_yaml"),
        (lambda d: d["rules"][0].__setitem__("languages", ["go"]), "bad_language"),
        (lambda d: d["rules"][0]["patterns"].append({"pattern-regex": "(a+)+"}), "bad_regex"),
        (lambda d: d["rules"][0].__setitem__("pattern", "x"), "bad_pattern"),
    ],
)
def test_validate_rendered_rejects(mutation, code):
    assert _code(validate_rendered, _mutate(mutation)) == code


@pytest.mark.parametrize(
    "text",
    [
        "",
        "rules: []\n",
        "- a\n",
        "rules:\n- &r {id: standards.abc}\n",
        "rules: !!python/object/apply:os.system ['x']\n",
        None,
        b"rules: []",
    ],
)
def test_validate_rendered_bad_yaml(text):
    assert _code(validate_rendered, text) == "bad_yaml"


def test_validate_rendered_duplicate_key():
    line = '  "severity": "ERROR"\n'
    assert line in _rendered()
    out = _rendered().replace(line, line + line)
    assert _code(validate_rendered, out) == "bad_yaml"


def test_validate_rendered_size_cap():
    assert _code(validate_rendered, _rendered() + "#" * R.RENDERED_MAX) == "too_large"


def test_validate_severity():
    from app.standards.rules import SEVERITIES, RuleError, validate_severity

    for sev in SEVERITIES:
        assert validate_severity(sev) == sev
    for bad in ("urgent", "", "HIGH", None, 3, ["high"]):
        with pytest.raises(RuleError) as exc:
            validate_severity(bad)
        assert exc.value.code == "bad_severity"
