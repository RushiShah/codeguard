from app.review.index.js_extract import extract
from app.review.index.languages import parse

NL = bytes([10])


def lines(*parts: str) -> bytes:
    return (NL.decode().join(parts) + NL.decode()).encode()


def idx(src: bytes, path: str = "m.js"):
    root, _ = parse(path, src)
    return extract(path, root, src)


JS = lines(
    'import D, {a as b, c} from "m";',  # 1
    'import * as ns from "n";',  # 2
    "export const f = (a, b) => a + b;",  # 3
    "const helper = function (x) {",  # 4
    "  return f(x);",  # 5
    "};",  # 6
    "function _hid() {}",  # 7
    "export class Svc extends mod.Base {",  # 8
    "  run(a) { helper(a); this.go(); return new Foo(); }",  # 9
    "  _p() {}",  # 10
    "  #q() {}",  # 11
    "}",  # 12
    "class Local extends Other { m() {} }",  # 13
    "class Plain { n() {} }",  # 14
    "export { helper };",  # 15
    "export default Local;",  # 16
)


def test_js_symbols_and_publicness():
    fi = idx(JS)
    got = {s.qualname: (s.kind, s.is_public, s.start_line) for s in fi.symbols}
    assert got["f"] == ("function", True, 3)
    assert got["helper"] == ("function", True, 4)  # via export { helper }
    assert got["_hid"] == ("function", False, 7)
    assert got["Svc"] == ("class", True, 8)
    assert got["Svc.run"] == ("method", True, 9)
    assert got["Svc._p"][1] is False and got["Svc.#q"][1] is False
    assert got["Local"] == ("class", True, 13)  # via export default
    assert got["Local.m"] == ("method", True, 13)
    assert got["Plain.n"] == ("method", False, 14)  # class never exported
    assert fi.language == "javascript" and fi.parse_error is False
    f = next(s for s in fi.symbols if s.name == "f")
    assert f.signature == "(a, b)"


def test_js_non_exported_helper_not_public():
    fi = idx(lines("const h = () => 1;", "function k() {}"))
    assert [(s.name, s.is_public) for s in fi.symbols] == [("h", False), ("k", False)]


def test_js_references_with_callers():
    fi = idx(JS)
    calls = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "call"]
    assert ("f", "helper", 5) in calls
    assert ("helper", "Svc.run", 9) in calls
    assert ("go", "Svc.run", 9) in calls
    assert ("Foo", "Svc.run", 9) in calls
    imps = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "import"]
    assert imps == [("D", None, 1), ("a", None, 1), ("c", None, 1)]
    ext = [(r.name, r.caller) for r in fi.references if r.kind == "extends"]
    assert ext == [("Base", None), ("Other", None)]


def test_js_require_is_plain_call():
    fi = idx(lines('const x = require("x");'))
    assert [(r.name, r.kind) for r in fi.references] == [("require", "call")]


TS = lines(
    'import {a as b} from "m";',  # 1
    "interface I { q(): void }",  # 2
    "export class A extends B<X> implements I {",  # 3
    "  private async m(x: number): Promise<string> { return new Foo(); }",  # 4
    "}",  # 5
    "export const f = (a: number, b: string): number => a + b;",  # 6
    "function g<T>(v: T): T { return fn<T>(v); }",  # 7
)


def test_ts_dialect():
    fi = idx(TS, "m.ts")
    assert fi.language == "typescript" and fi.parse_error is False
    names = {s.qualname: s for s in fi.symbols}
    assert "I" not in names
    assert names["A"].kind == "class" and names["A"].is_public
    assert names["A.m"].signature == "(x: number): Promise<string>"
    assert names["A.m"].is_public
    assert names["f"].signature == "(a: number, b: string): number"
    assert names["f"].is_public and not names["g"].is_public
    imps = [(r.name, r.caller, r.line) for r in fi.references if r.kind == "import"]
    assert imps == [("a", None, 1)]
    assert [(r.name, r.caller) for r in fi.references if r.kind == "extends"] == [("B", None)]
    calls = [(r.name, r.caller) for r in fi.references if r.kind == "call"]
    assert ("Foo", "A.m") in calls and ("fn", "g") in calls


def test_tsx_dialect():
    fi = idx(
        lines(
            "export const C = () => <div>{foo()}</div>;",
            "class K extends React.Component { render() { return <A/>; } }",
        ),
        "m.tsx",
    )
    assert fi.language == "tsx" and fi.parse_error is False
    assert [(s.qualname, s.kind) for s in fi.symbols] == [
        ("C", "function"),
        ("K", "class"),
        ("K.render", "method"),
    ]
    assert [(r.name, r.caller) for r in fi.references if r.kind == "call"] == [("foo", "C")]
    ext = [(r.name, r.caller) for r in fi.references if r.kind == "extends"]
    assert ext == [("Component", None)]


def test_member_chain_and_super_ignored():
    fi = idx(lines("class Q extends P { constructor() { super(); a.b.c(); } }"))
    assert [r.name for r in fi.references if r.kind == "call"] == ["c"]


def test_syntax_error_returns_index():
    fi = idx(lines("function ok() {}", "function broken( {{{", "const z = ;"))
    assert fi.parse_error is True
    assert any(s.name == "ok" for s in fi.symbols)


def test_deeply_nested_arrays_no_recursion_error():
    n = 3500
    for path in ("m.js", "m.ts", "m.tsx"):
        src = ("function f() {" + "[" * n + "g()" + "]" * n + "}" + NL.decode()).encode()
        root, _ = parse(path, src)
        depth, node = 0, root
        while node.child_count:  # iterative probe down to the innermost call
            if node.type == "array":
                node = node.children[1]
            elif node.type == "call_expression":
                break
            elif node.type == "statement_block":
                node = node.children[1]
            else:
                node = node.children[-1]
            depth += 1
        assert depth > n and node.type == "call_expression"
        fi = extract(path, root, src)
        assert [s.name for s in fi.symbols] == ["f"]
        assert [(r.name, r.caller) for r in fi.references if r.kind == "call"] == [("g", "f")]
