import json
from pathlib import Path

import pytest

from app.config import Settings
from app.review.tools.ruff import ADAPTER
from app.review.tools.types import ToolFinding

BS = chr(92)
SAMPLE = Path(__file__).parent / "samples" / "ruff.json"
WHY = "Reported by Ruff as a likely runtime error or syntax problem."


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _item(**over) -> dict:
    base = {
        "cell": None,
        "code": "F821",
        "end_location": {"column": 26, "row": 2},
        "filename": "/src/pkg/undef.py",
        "fix": None,
        "location": {"column": 12, "row": 2},
        "message": "Undefined name `undefined_name`",
        "noqa_row": 2,
        "url": "https://docs.astral.sh/ruff/rules/undefined-name",
    }
    base.update(over)
    return base


def _parse(items) -> list[ToolFinding]:
    return ADAPTER.parse(json.dumps(items).encode())


# --- adapter shape -------------------------------------------------------------


def test_adapter_identity():
    assert ADAPTER.name == "ruff"
    assert ADAPTER.uses_rules is False
    assert ADAPTER.ok_exit_codes == frozenset({0, 1})
    assert ADAPTER.mask_paths == ()
    assert dict(getattr(ADAPTER, "env", {})) == {}
    assert ADAPTER.image(_settings()) == "ghcr.io/astral-sh/ruff:0.8.4"
    assert ADAPTER.image(_settings(ruff_image="example/ruff:1")) == "example/ruff:1"


def test_spec_args_exact():
    # The image entrypoint is /ruff, so argv starts with the subcommand.
    assert ADAPTER.spec_args(_settings()) == [
        "check", "/src",
        "--isolated",
        "--output-format", "json",
        "--select", "E9,F63,F7,F82",
        "--no-cache",
        "--ignore-noqa",
        "--no-respect-gitignore",
        "--force-exclude",
        "--extend-exclude", "node_modules",
        "--extend-exclude", "vendor",
        "--extend-exclude", "dist",
        "--extend-exclude", "build",
    ]


def test_spec_args_select_from_settings():
    args = ADAPTER.spec_args(_settings(ruff_select="E9,F821"))
    assert args.count("--select") == 1
    assert args[args.index("--select") + 1] == "E9,F821"


def test_spec_args_security_properties():
    args = ADAPTER.spec_args(_settings())
    assert args[:2] == ["check", "/src"]
    assert args.count("/src") == 1
    # Repo-controlled configuration and suppression are off: ruff.toml/pyproject.toml,
    # .gitignore/.ignore/.git/info/exclude, and # noqa / # ruff: noqa comments.
    assert "--isolated" in args
    assert "--ignore-noqa" in args
    assert "--no-respect-gitignore" in args
    assert "--no-cache" in args
    assert args[args.index("--output-format") + 1] == "json"
    for flag in ("--exit-zero", "-e", "--fix", "--unsafe-fixes", "--add-noqa", "--config",
                 "--respect-gitignore", "--preview", "--watch", "--exclude", "--extend-select",
                 "--ignore", "--extend-ignore", "--per-file-ignores", "--statistics"):
        assert flag not in args
    # --extend-exclude keeps ruff's default excludes (.git, .venv, venv, .tox, ...).
    excludes = [args[i + 1] for i, a in enumerate(args) if a == "--extend-exclude"]
    assert excludes == ["node_modules", "vendor", "dist", "build"]


def test_spec_args_is_fresh_list():
    a = ADAPTER.spec_args(_settings())
    a.append("x")
    assert "x" not in ADAPTER.spec_args(_settings())


# --- parse: recorded real output ---------------------------------------------------


def test_sample_is_real_ruff_output():
    data = json.loads(SAMPLE.read_bytes())
    assert len(data) == 8
    assert [d["code"] for d in data] == [
        "F821", "E902", "F632", "F706", "F821", None, None, "F821"
    ]
    assert data[0]["cell"] == 3  # notebook cell-relative coordinates


def test_parse_recorded_sample():
    findings = ADAPTER.parse(SAMPLE.read_bytes())
    # The notebook finding (cell-relative rows) is dropped.
    assert [(f.path, f.rule_id, f.start_line, f.end_line, f.severity) for f in findings] == [
        ("pkg/badutf8.py", "ruff:E902", 1, 1, "high"),
        ("pkg/f63.py", "ruff:F632", 1, 1, "high"),
        ("pkg/f7.py", "ruff:F706", 4, 4, "high"),
        ("pkg/noqa.py", "ruff:F821", 1, 1, "medium"),
        ("pkg/syntax.py", "ruff:syntax-error", 1, 1, "high"),
        ("pkg/syntax.py", "ruff:syntax-error", 1, 2, "high"),
        ("pkg/undef.py", "ruff:F821", 2, 2, "medium"),
    ]
    for f in findings:
        assert f.tool == "ruff"
        assert f.confidence == "high"
        assert f.why == WHY
        assert f.snippet == ""
        assert f.title == f.description

    by_path = {f.path: f for f in findings}
    u = by_path["pkg/undef.py"]
    assert u.title == "Undefined name `undefined_name`"
    assert u.suggested_fix is None
    i = by_path["pkg/f63.py"]
    assert i.title == "Use `==` to compare constant literals"
    assert i.suggested_fix == "Replace `is` with `==`"
    s = [f for f in findings if f.path == "pkg/syntax.py"]
    assert s[0].title == "SyntaxError: Expected a parameter or the end of the parameter list"
    assert by_path["pkg/badutf8.py"].title == "stream did not contain valid UTF-8"


# --- parse: fields -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "severity"),
    [
        ("E902", "high"), ("E999", "high"), ("E9", "high"),
        ("F631", "high"), ("F632", "high"), ("F634", "high"),
        ("F701", "high"), ("F706", "high"), ("F704", "high"),
        ("F821", "medium"), ("F822", "medium"), ("F401", "medium"), ("E501", "medium"),
        ("F6", "medium"), ("F601", "medium"), ("E", "medium"), ("RUF100", "medium"),
    ],
)
def test_severity_by_code(code, severity):
    [f] = _parse([_item(code=code)])
    assert f.rule_id == "ruff:" + code
    assert f.severity == severity


@pytest.mark.parametrize("bad", [None, "", 5, ["F821"], {"x": 1}, True])
def test_missing_code_is_syntax_error(bad):
    [f] = _parse([_item(code=bad, message="SyntaxError: Expected ')'")])
    assert f.rule_id == "ruff:syntax-error"
    assert f.severity == "high"
    assert f.title == "SyntaxError: Expected ')'"


def test_code_key_absent_is_syntax_error():
    item = _item()
    del item["code"]
    [f] = _parse([item])
    assert f.rule_id == "ruff:syntax-error"
    assert f.severity == "high"


def test_rule_id_bounded():
    [f] = _parse([_item(code="F" * 5000)])
    assert f.rule_id.startswith("ruff:F")
    assert len(f.rule_id) <= 200


def test_text_fields_bounded_and_cleaned():
    [f] = _parse([_item(message="m\x00" + "x" * 5000,
                        fix={"message": "f\x00" + "y" * 5000, "edits": []})])
    assert len(f.title) <= 512 and "\x00" not in f.title
    assert len(f.description) <= 2000 and "\x00" not in f.description
    assert f.title.startswith("mx") and f.description.startswith("mx")
    assert f.suggested_fix is not None
    assert len(f.suggested_fix) <= 2000 and f.suggested_fix.startswith("fy")


@pytest.mark.parametrize("bad", [None, "", 5, ["m"]])
def test_missing_message_uses_rule_id_as_title(bad):
    [f] = _parse([_item(message=bad)])
    assert f.title == "ruff:F821"
    assert f.description == ""


@pytest.mark.parametrize(
    ("fix", "expected"),
    [
        (None, None),
        ({"applicability": "safe", "edits": [], "message": "Replace `is` with `==`"},
         "Replace `is` with `==`"),
        ({"applicability": "safe", "edits": [], "message": None}, None),
        ({"edits": []}, None),
        ({"message": ""}, None),
        ({"message": 5}, None),
        ("Replace", None),
        (["x"], None),
    ],
)
def test_suggested_fix_from_fix_message(fix, expected):
    [f] = _parse([_item(fix=fix)])
    assert f.suggested_fix == expected


def test_snippet_always_empty_and_noqa_row_ignored():
    [f] = _parse([_item(noqa_row=99, url="https://evil.example/")])
    assert f.snippet == ""
    assert (f.start_line, f.end_line) == (2, 2)
    for value in f.__dict__.values():
        assert "evil.example" not in str(value)


# --- parse: notebooks ----------------------------------------------------------------


@pytest.mark.parametrize("cell", [1, 3, 0, "3"])
def test_notebook_cell_findings_dropped(cell):
    # Rows are relative to the cell, not lines of the .ipynb file on disk.
    assert _parse([_item(cell=cell, filename="/src/nb/n.ipynb")]) == []


def test_cell_null_or_absent_kept():
    item = _item()
    del item["cell"]
    assert len(_parse([item, _item(cell=None)])) == 2


# --- parse: paths and lines -------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["/etc/passwd", "../x", "/src/../etc/passwd", "C:/x", "/io/x.py", "", None, 5]
)
def test_unsafe_path_dropped(bad):
    assert [f.path for f in _parse([_item(filename=bad), _item(filename="/src/ok.py")])] == [
        "ok.py"
    ]
    assert _parse([_item(filename=bad)]) == []


def test_src_prefix_stripped_and_backslashes_normalised():
    [f] = _parse([_item(filename="/src" + BS + "app" + BS + "a.py")])
    assert f.path == "app/a.py"
    [f] = _parse([_item(filename="app/b.py")])
    assert f.path == "app/b.py"


@pytest.mark.parametrize("bad", [0, -1, None, "3", True, 2.5])
def test_bad_start_row_dropped(bad):
    assert _parse([_item(location={"column": 1, "row": bad})]) == []


@pytest.mark.parametrize("bad", [None, "x", 3, []])
def test_location_not_object_dropped(bad):
    assert _parse([_item(location=bad)]) == []


@pytest.mark.parametrize(
    ("end", "expected"),
    [
        ({"column": 1, "row": 9}, 9),
        ({"column": 1, "row": 2}, 5),
        ({"column": 1, "row": 0}, 5),
        ({"column": 1, "row": True}, 5),
        ({"column": 1}, 5),
        (None, 5),
        ("x", 5),
    ],
)
def test_end_row_validated_and_clamped(end, expected):
    [f] = _parse([_item(location={"column": 1, "row": 5}, end_location=end)])
    assert (f.start_line, f.end_line) == (5, expected)


def test_non_object_items_skipped():
    findings = _parse([1, "x", None, [], _item()])
    assert len(findings) == 1


# --- parse: empty / invalid ----------------------------------------------------------


def test_clean_output_is_no_findings():
    # A clean ruff run prints "[]" (verified live, exit 0).
    assert ADAPTER.parse(b"[]") == []
    assert ADAPTER.parse(b"[]\n") == []


# Empty stdout means ruff failed (e.g. exit 2 on a bad option): never "no findings".
@pytest.mark.parametrize(
    "raw",
    [b"", b"   \n", b"null", b"{not json", b"[1,", b"\xff\xfe", b"{}", b'"x"', b"3",
     b'{"results": []}'],
)
def test_invalid_output_raises(raw):
    with pytest.raises(ValueError):
        ADAPTER.parse(raw)
