from app.review.index.dart_extract import extract
from app.review.index.languages import parse

NL = bytes([10])


def lines(*parts: str) -> bytes:
    return (NL.decode().join(parts) + NL.decode()).encode()


def idx(src: bytes, path: str = "lib/m.dart"):
    root, _ = parse(path, src)
    return extract(path, root, src)


DART = lines(
    "import 'package:x/y.dart';",  # 1
    'export "src/z.dart" show A;',  # 2
    "import 'dart:async' as a;",  # 3
    "class Svc extends Base with Mix implements Iface, Other {",  # 4
    "  Svc.named(int a) : super();",  # 5
    "  Svc(this.x);",  # 6
    "  int run(int a, {String? b}) { foo(); a.b(); Foo(); new Bar(); return 1; }",  # 7
    "  void _hid() => baz();",  # 8
    "  String get g => 'x';",  # 9
    "  void abs(int x);",  # 10
    "  static void st() { a?.b2(); c..d()..e(); g2<int>(); const K(); new p.Q(); }",  # 11
    "}",  # 12
    "Future<void> top(int x) async {",  # 13
    "  int inner(int y) { return z(); }",  # 14
    "  return helper(x);",  # 15
    "}",  # 16
    "_priv() {}",  # 17
    "class _P {}",  # 18
    "mixin M on Svc { void mm() {} }",  # 19
    "class X = Y with Z;",  # 20
)


def test_dart_symbols_kinds_lines_publicness():
    fi = idx(DART)
    got = {s.qualname: (s.kind, s.is_public, s.start_line, s.end_line) for s in fi.symbols}
    assert got == {
        "Svc": ("class", True, 4, 12),
        "Svc.named": ("method", True, 5, 5),
        "Svc.Svc": ("method", True, 6, 6),
        "Svc.run": ("method", True, 7, 7),
        "Svc._hid": ("method", False, 8, 8),
        "Svc.g": ("method", True, 9, 9),
        "Svc.abs": ("method", True, 10, 10),
        "Svc.st": ("method", True, 11, 11),
        "top": ("function", True, 13, 16),
        "top.inner": ("function", True, 14, 14),
        "_priv": ("function", False, 17, 17),
        "_P": ("class", False, 18, 18),
        "M": ("class", True, 19, 19),
        "M.mm": ("method", True, 19, 19),
        "X": ("class", True, 20, 20),
    }
    assert fi.language == "dart" and fi.parse_error is False
    assert fi.path == "lib/m.dart"


def test_dart_signatures():
    fi = idx(DART)
    sig = {s.qualname: s.signature for s in fi.symbols}
    assert sig["Svc.run"] == "(int a, {String? b}): int"
    assert sig["Svc.named"] == "(int a)"
    assert sig["Svc._hid"] == "(): void"
    assert sig["top"] == "(int x): Future<void>"
    assert sig["_priv"] == "()"
    assert sig["Svc"] == ""
    hashes = {s.body_hash for s in fi.symbols}
    assert len(hashes) == len(fi.symbols)


def test_dart_calls_with_callers():
    fi = idx(DART)
    calls = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "call"]
    assert calls == [
        ("foo", "Svc.run", 7),
        ("b", "Svc.run", 7),
        ("Foo", "Svc.run", 7),
        ("Bar", "Svc.run", 7),
        ("baz", "Svc._hid", 8),
        ("b2", "Svc.st", 11),
        ("d", "Svc.st", 11),
        ("e", "Svc.st", 11),
        ("g2", "Svc.st", 11),
        ("K", "Svc.st", 11),
        ("Q", "Svc.st", 11),
        ("z", "top.inner", 14),
        ("helper", "top", 15),
    ]


def test_dart_imports_and_extends():
    fi = idx(DART)
    imps = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "import"]
    assert imps == [("y", None, 1), ("z", None, 2), ("async", None, 3)]
    ext = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "extends"]
    assert ext == [
        ("Base", None, 4),
        ("Mix", None, 4),
        ("Iface", None, 4),
        ("Other", None, 4),
        ("Y", None, 20),
        ("Z", None, 20),
    ]


def test_dart_field_initializer_call_attributed_to_class():
    # extends stays module-level (caller None); a call in a field
    # initializer is attributed to the enclosing class.
    fi = idx(lines("class A extends p.B<int> { int f = init(); }"))
    refs = [(r.name, r.caller, r.kind) for r in fi.references]
    assert refs == [("B", None, "extends"), ("init", "A", "call")]


def test_dart_prefixed_and_named_constructor_calls():
    fi = idx(lines("void f() { new p.Q(); R.named(); new S.c(); }"))
    assert [(r.name, r.caller) for r in fi.references] == [("Q", "f"), ("named", "f"), ("c", "f")]


def test_dart_syntax_error_does_not_raise():
    fi = idx(lines("void ok() { a(); }", "class { void ( {{{"))
    assert fi.parse_error is True
    assert any(s.name == "ok" for s in fi.symbols)
    assert ("a", "ok") in [(r.name, r.caller) for r in fi.references]


def test_dart_deep_nesting_reaches_innermost_call():
    n = 3000
    src = ("void deep() { return " + "(" * n + "g()" + ")" * n + "; }").encode()
    root, _ = parse("d.dart", src)
    # iterative depth probe: tree must be deeper than the nesting count
    best, stack = 0, [(root, 1)]
    while stack:
        node, d = stack.pop()
        best = max(best, d)
        stack.extend((c, d + 1) for c in node.children)
    assert best > n
    fi = extract("d.dart", root, src)
    assert [s.qualname for s in fi.symbols] == ["deep"]
    assert [(r.name, r.caller, r.kind) for r in fi.references] == [("g", "deep", "call")]
