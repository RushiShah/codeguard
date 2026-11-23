"""Dart symbol and reference extractor (iterative).

tree-sitter-dart 0.1.0 has no wrapping function node: a function or method
is a signature node followed by a sibling ``function_body``. The signature
owner claims that body (pushing it with the new scope) and the parent skips
it. Calls have no node of their own either: they are a ``selector`` holding
an ``argument_part`` whose callee is the preceding sibling, so each stack
entry carries its previous sibling.
"""

import hashlib
from pathlib import PurePosixPath

from tree_sitter import Node

from app.review.index.languages import language_for
from app.review.index.types import FileIndex, Reference, Symbol, clean_text

_NAME_LIMIT = 255
_SIG_LIMIT = 500
_PATH_LIMIT = 1024

Scope = tuple[tuple[str, str], ...]

_CLASS_TYPES = (
    "class_definition",
    "mixin_declaration",
    "extension_declaration",
    "enum_declaration",
)
_INNER_SIGS = (
    "function_signature",
    "getter_signature",
    "setter_signature",
    "constructor_signature",
    "factory_constructor_signature",
    "constant_constructor_signature",
    "redirecting_factory_constructor_signature",
)
_WRAPPERS = ("method_signature", "declaration")
_BODY_OWNERS = ("method_signature", *_INNER_SIGS)
_RET_SIGS = ("function_signature", "getter_signature", "setter_signature")
_SIG_KEYWORDS = ("get", "set", "static", "external", "operator")
_MEMBER_SELECTORS = ("unconditional_assignable_selector", "conditional_assignable_selector")
_HEADER_PARTS = ("superclass", "mixins", "interfaces", "mixin_application_class", "mixin_application")


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _child(node: Node, types: tuple[str, ...]) -> Node | None:
    for c in node.children:
        if c.type in types:
            return c
    return None


def _last_identifier(node: Node) -> Node | None:
    for c in reversed(node.children):
        if c.type == "identifier":
            return c
    return None


def _callee(prev: Node | None) -> Node | None:
    """Identifier node named by the sibling preceding a call's selector."""
    if prev is None:
        return None
    if prev.type == "identifier":
        return prev
    if prev.type == "selector":
        prev = _child(prev, _MEMBER_SELECTORS)
        if prev is None:
            return None
    if prev.type in _MEMBER_SELECTORS:
        return _child(prev, ("identifier",))
    return None


def _uri_stem(node: Node) -> str | None:
    """Stem of the first uri in an import/export directive."""
    spec = _child(node, ("library_import", "library_export"))
    if spec is not None and spec.type == "library_import":
        spec = _child(spec, ("import_specification",))
    conf = _child(spec, ("configurable_uri",)) if spec is not None else None
    uri = _child(conf, ("uri",)) if conf is not None else None
    lit = _child(uri, ("string_literal",)) if uri is not None else None
    if lit is None:
        return None
    raw = _text(lit).strip()
    if raw[:1] in ("r", "R"):
        raw = raw[1:]
    value = raw.strip("'\"")
    segment = value.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return PurePosixPath(segment).stem if segment else None


def _signature(inner: Node, name: Node) -> str:
    params = _child(inner, ("formal_parameter_list",))
    if params is None:
        return ""
    signature = _collapse(_text(params))
    if inner.type in _RET_SIGS:
        parts = [
            c
            for c in inner.children
            if c.start_byte < name.start_byte and c.type not in _SIG_KEYWORDS
        ]
        if parts:
            ret = (inner.text or b"")[
                parts[0].start_byte - inner.start_byte : parts[-1].end_byte - inner.start_byte
            ]
            signature += ": " + _collapse(ret.decode("utf-8", errors="replace"))
    return signature


def extract(path: str, root: Node, src: bytes) -> FileIndex:
    spath = clean_text(path, _PATH_LIMIT)
    symbols: list[Symbol] = []
    refs: list[Reference] = []

    def ref(name_node: Node | None, caller: str | None, kind: str, name: str | None = None) -> None:
        if name is None and name_node is not None:
            name = _text(name_node)
        if not name or name_node is None:
            return
        refs.append(
            Reference(
                name=clean_text(name, _NAME_LIMIT),
                line=name_node.start_point[0] + 1,
                caller=caller,
                kind=kind,
                path=spath,
            )
        )

    def add(node: Node, end: Node, name: str, qual: str, kind: str, signature: str) -> None:
        body = src[node.start_byte : end.end_byte].decode("utf-8", errors="replace")
        body = clean_text(_collapse(body), 1 << 30)
        symbols.append(
            Symbol(
                name=name,
                qualname=qual,
                kind=kind,
                path=spath,
                start_line=node.start_point[0] + 1,
                end_line=end.end_point[0] + 1,
                signature=clean_text(signature, _SIG_LIMIT),
                body_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                is_public=not name.startswith("_"),
            )
        )

    stack: list[tuple[Node, Scope, Node | None]] = [(root, (), None)]
    while stack:
        node, scope, prev = stack.pop()
        caller = scope[-1][0] if scope else None
        ntype = node.type
        child_scope = scope

        owner = ntype in _WRAPPERS or (
            ntype in _INNER_SIGS and (node.parent is None or node.parent.type not in _WRAPPERS)
        )
        if owner:
            inner = node if ntype in _INNER_SIGS else _child(node, _INNER_SIGS)
            if inner is not None or ntype == "method_signature":
                body = node.next_sibling if ntype in _BODY_OWNERS else None
                if body is not None and body.type != "function_body":
                    body = None
                name_node = _last_identifier(inner) if inner is not None else None
                if inner is not None and name_node is not None:
                    name = clean_text(_text(name_node), _NAME_LIMIT)
                    qual = clean_text(f"{caller}.{name}" if caller else name, _NAME_LIMIT)
                    in_class = bool(scope) and scope[-1][1] == "class"
                    kind = "method" if in_class else "function"
                    add(node, body or node, name, qual, kind, _signature(inner, name_node))
                    child_scope = scope + ((qual, kind),)
                if body is not None:
                    stack.append((body, child_scope, node))
        elif ntype in _CLASS_TYPES:
            # mixin_declaration has no name field; a mixin application
            # (`class X = Y with Z;`) nests its name one level down
            name_node = node.child_by_field_name("name")
            if name_node is None:
                name_node = _child(node, ("identifier",))
            app = _child(node, ("mixin_application_class",))
            if name_node is None and app is not None:
                name_node = _child(app, ("identifier",))
            if name_node is not None:
                name = clean_text(_text(name_node), _NAME_LIMIT)
                qual = clean_text(f"{caller}.{name}" if caller else name, _NAME_LIMIT)
                add(node, node, name, qual, "class", "")
                child_scope = scope + ((qual, "class"),)
            parts = [c for c in reversed(node.children) if c.type in _HEADER_PARTS]
            while parts:
                part = parts.pop()
                for target in part.children:
                    nxt = target.next_sibling
                    if target.type == "type_identifier" and (nxt is None or nxt.type != "."):
                        # a type_identifier followed by "." is an import prefix
                        ref(target, caller, "extends")
                    elif target.type in _HEADER_PARTS:
                        parts.append(target)
        elif ntype == "selector" and _child(node, ("argument_part",)) is not None:
            ref(_callee(prev), caller, "call")
        elif ntype == "cascade_section" and _child(node, ("argument_part",)) is not None:
            sel = _child(node, ("cascade_selector",))
            ref(_child(sel, ("identifier",)) if sel is not None else None, caller, "call")
        elif ntype in ("new_expression", "const_object_expression"):
            # last name before the arguments: `new p.Q()` -> Q, `new R.named()` -> named
            types = [c for c in node.children if c.type in ("type_identifier", "identifier")]
            ref(types[-1] if types else None, caller, "call")
        elif ntype == "import_or_export":
            ref(node, caller, "import", _uri_stem(node))
            continue

        children = node.children
        for i in range(len(children) - 1, -1, -1):
            child = children[i]
            before = children[i - 1] if i else None
            # the preceding signature owner already pushed this body
            if child.type == "function_body" and before is not None and before.type in _BODY_OWNERS:
                continue
            stack.append((child, child_scope, before))

    return FileIndex(
        path=spath,
        language=language_for(path) or "dart",
        symbols=symbols,
        references=refs,
        parse_error=root.has_error,
    )
