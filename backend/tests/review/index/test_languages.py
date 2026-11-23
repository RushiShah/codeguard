from app.review.index.languages import ecosystem_for, language_for, parse, walk
from app.review.index.types import clean_text


def test_language_for():
    assert language_for("a/B.PY") == "python"
    assert language_for("x.mjs") == "javascript"
    assert language_for("x.jsx") == "javascript"
    assert language_for("x.cjs") == "javascript"
    assert language_for("x.ts") == "typescript"
    assert language_for("x.tsx") == "tsx"
    assert language_for("x.php") == "php"
    assert language_for("x.dart") == "dart"
    assert language_for("x.txt") is None
    assert language_for("Makefile") is None


def test_ecosystem_for():
    assert ecosystem_for("python") == "python"
    assert ecosystem_for("javascript") == "js_ts"
    assert ecosystem_for("typescript") == "js_ts"
    assert ecosystem_for("tsx") == "js_ts"
    assert ecosystem_for("php") == "php"
    assert ecosystem_for("dart") == "dart"


def test_parse_reports_syntax_error():
    result = parse("x.py", b"def f(:\n")
    assert result is not None
    root, has_error = result
    assert has_error is True
    assert root.type == "module"


def test_parse_clean_source():
    result = parse("x.py", b"def f():\n    return 1\n")
    assert result is not None
    assert result[1] is False


def test_parse_arbitrary_bytes_does_not_raise():
    assert parse("x.py", bytes(range(256))) is not None


def test_parse_every_language():
    for name in ("a.py", "a.js", "a.ts", "a.tsx", "a.php", "a.dart"):
        assert parse(name, b"") is not None


def test_parse_unsupported_extension():
    assert parse("x.unknown", b"") is None


def test_walk_is_preorder():
    result = parse("x.py", b"a = 1\n")
    assert result is not None
    types = [n.type for n in walk(result[0])]
    assert types[0] == "module"
    assert types[1] == "expression_statement"
    assert "assignment" in types


def test_walk_deep_nesting_no_recursion_error():
    result = parse("x.py", ("(" * 5000 + "1" + ")" * 5000).encode())
    assert result is not None
    assert sum(1 for _ in walk(result[0])) > 0


def test_clean_text():
    assert clean_text("a" + chr(0) + "b" + chr(0xD800), 10) == "ab"
    assert clean_text("x" * 20, 5) == "xxxxx"
