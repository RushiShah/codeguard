from app.review.index.languages import parse
from app.review.index.py_extract import extract

NL = bytes([10])
CR = bytes([13])


def lines(*parts: str) -> bytes:
    return (NL.decode().join(parts) + NL.decode()).encode()


def idx(src: bytes, path: str = "m.py"):
    root, _ = parse(path, src)
    return extract(path, root, src)


SRC = lines(
    "import os",  # 1
    "",  # 2
    "",  # 3
    "class Outer:",  # 4
    "    def run(self, a, b=1) -> int:",  # 5
    "        def inner():",  # 6
    "            return 1",  # 7
    "        return inner()",  # 8
    "",  # 9
    "    def _private(self):",  # 10
    "        pass",  # 11
    "",  # 12
    "    def __init__(self):",  # 13
    "        pass",  # 14
    "",  # 15
    "",  # 16
    "def top():",  # 17
    "    pass",  # 18
)


def test_symbols_qualnames_kinds_lines():
    fi = idx(SRC)
    got = {s.qualname: (s.kind, s.start_line, s.end_line) for s in fi.symbols}
    assert got["Outer"] == ("class", 4, 14)
    assert got["Outer.run"] == ("method", 5, 8)
    assert got["Outer.run.inner"] == ("function", 6, 7)
    assert got["top"] == ("function", 17, 18)
    assert fi.language == "python" and fi.parse_error is False


def test_decorated_definition_found_and_starts_at_def():
    fi = idx(lines("@dec", "@dec2(1)", "def f():", "    pass"))
    (s,) = fi.symbols
    assert s.name == "f" and s.start_line == 3


def test_is_public():
    pub = {s.name: s.is_public for s in idx(SRC).symbols}
    assert pub["run"] is True
    assert pub["_private"] is False
    assert pub["__init__"] is False


def test_signature_normalised():
    fi = idx(lines("def f(a,", "      b=1)   ->   int:", "    pass"))
    assert fi.symbols[0].signature == "(a, b=1) -> int"
    fi = idx(lines("def g(x):", "    pass"))
    assert fi.symbols[0].signature == "(x)"


def test_calls_with_callers():
    fi = idx(lines("foo()", "", "def f():", "    foo()", "    obj.bar()", "    a.b.baz()"))
    calls = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "call"]
    assert calls == [("foo", None, 1), ("foo", "f", 4), ("bar", "f", 5), ("baz", "f", 6)]


def test_imports_and_extends():
    fi = idx(
        lines(
            "import a.b",
            "import x.y as z",
            "from a import b as c, d",
            "from . import e",
            "class X(Base, mixin.M, metaclass=Meta):",
            "    pass",
        )
    )
    imps = [r.name for r in fi.references if r.kind == "import"]
    assert imps == ["b", "y", "b", "d", "e"]
    ext = [r.name for r in fi.references if r.kind == "extends"]
    assert ext == ["Base", "M"]


def test_crlf_bom_and_invalid_utf8():
    base = lines("def a():", "    pass", "", "", "def b():", "    x = 1")
    plain = {s.name: (s.start_line, s.end_line) for s in idx(base).symbols}
    crlf = base.replace(NL, CR + NL)
    bom = bytes([0xEF, 0xBB, 0xBF]) + crlf
    assert {s.name: (s.start_line, s.end_line) for s in idx(crlf).symbols} == plain
    assert {s.name: (s.start_line, s.end_line) for s in idx(bom).symbols} == plain
    bad = b"def f():" + NL + b"    s = '" + bytes([0xFF, 0xFE]) + b"'" + NL + b"    g(s)" + NL
    fi = idx(bad)
    assert [s.name for s in fi.symbols] == ["f"]


def test_body_hash():
    a = idx(lines("def f():", "    x = 1", "    return x")).symbols[0].body_hash
    b = idx(lines("def f():", "        x   =  1", "", "        return x")).symbols[0].body_hash
    c = idx(lines("def f():", "    x = 2", "    return x")).symbols[0].body_hash
    assert a == b
    assert a != c


def test_deeply_nested_parens_no_recursion_error():
    n = 3000
    src = ("def f():" + NL.decode() + "    x = " + "(" * n + "g()" + ")" * n + NL.decode()).encode()
    root, _ = parse("m.py", src)
    depth, node = 0, root
    while node.child_count:  # iterative depth probe along the last child
        node = node.children[-1] if node.type != "parenthesized_expression" else node.children[1]
        depth += 1
        if node.type == "call":
            break
    assert depth > n  # tree really is deep, not error-recovered shallow
    fi = extract("m.py", root, src)
    assert [s.name for s in fi.symbols] == ["f"]
    assert [(r.name, r.caller) for r in fi.references if r.kind == "call"] == [("g", "f")]
