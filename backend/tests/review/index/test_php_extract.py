from app.review.index.languages import parse
from app.review.index.php_extract import extract

NL = bytes([10])
BS = chr(92)


def lines(*parts: str) -> bytes:
    return (NL.decode().join(parts) + NL.decode()).encode()


def idx(src: bytes, path: str = "m.php"):
    root, _ = parse(path, src)
    return extract(path, root, src)


PHP = lines(
    "<?php",  # 1
    f"namespace App{BS}Svc;",  # 2
    f"use Foo{BS}Bar;",  # 3
    f"use Foo{BS}{{Baz, Qux}};",  # 4
    f"class Svc extends Base implements Iface, Other{BS}Ifc {{",  # 5
    "  public function run(int $a): string { helper($a); A::s(); $this->go(); return new B(); }",  # 6
    "  private function hid() {}",  # 7
    "  protected function prot() {}",  # 8
    "  function bare() {}",  # 9
    "}",  # 10
    "interface Iface extends Parent1 {}",  # 11
    "trait Tr { function t() {} }",  # 12
    "function helper($x) { require 'x.php'; return strlen($x); }",  # 13
)


def test_php_symbols_and_publicness():
    fi = idx(PHP)
    got = {s.qualname: (s.kind, s.is_public, s.start_line) for s in fi.symbols}
    assert got["Svc"] == ("class", True, 5)
    assert got["Svc.run"] == ("method", True, 6)
    assert got["Svc.hid"] == ("method", False, 7)
    assert got["Svc.prot"] == ("method", False, 8)
    assert got["Svc.bare"] == ("method", True, 9)
    assert got["Iface"] == ("class", True, 11)
    assert got["Tr"] == ("class", True, 12)
    assert got["Tr.t"] == ("method", True, 12)
    assert got["helper"] == ("function", True, 13)
    assert fi.language == "php" and fi.parse_error is False
    run = next(s for s in fi.symbols if s.name == "run")
    assert run.signature == "(int $a): string"
    helper = next(s for s in fi.symbols if s.name == "helper")
    assert helper.signature == "($x)"


def test_php_references_with_callers():
    fi = idx(PHP)
    calls = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "call"]
    assert ("helper", "Svc.run", 6) in calls
    assert ("s", "Svc.run", 6) in calls
    assert ("go", "Svc.run", 6) in calls
    assert ("B", "Svc.run", 6) in calls
    assert ("strlen", "helper", 13) in calls
    # require produces no reference
    assert not any(r.name == "x.php" for r in fi.references)
    imps = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "import"]
    assert imps == [("Bar", None, 3), ("Baz", None, 4), ("Qux", None, 4)]
    ext = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "extends"]
    assert ext == [
        ("Base", None, 5),
        ("Iface", None, 5),
        ("Ifc", None, 5),
        ("Parent1", None, 11),
    ]


def test_php_qualified_call_and_new_use_last_segment():
    fi = idx(lines("<?php", f"function f() {{ {BS}Foo{BS}g(); new {BS}X{BS}Y(); }}"))
    assert [(r.name, r.caller) for r in fi.references] == [("g", "f"), ("Y", "f")]


def test_php_leading_html_before_tag():
    fi = idx(lines("<html><body>", "<?php function hi() { go(); } ?>", "</body></html>"))
    assert [s.name for s in fi.symbols] == ["hi"]
    assert [(r.name, r.caller) for r in fi.references] == [("go", "hi")]
    assert fi.parse_error is False


def test_php_syntax_error_does_not_raise():
    fi = idx(lines("<?php", "function ok() { a(); }", "class { function ( {{{"))
    assert fi.parse_error is True
    assert any(s.name == "ok" for s in fi.symbols)


def test_php_deep_nesting_reaches_innermost_call():
    n = 3000
    src = ("<?php function deep() { return " + "(" * n + "g()" + ")" * n + "; }").encode()
    root, _ = parse("d.php", src)
    # iterative depth probe: tree must be deeper than the nesting count
    best, stack = 0, [(root, 1)]
    while stack:
        node, d = stack.pop()
        best = max(best, d)
        stack.extend((c, d + 1) for c in node.children)
    assert best > n
    fi = extract("d.php", root, src)
    assert [(r.name, r.caller, r.kind) for r in fi.references] == [("g", "deep", "call")]
