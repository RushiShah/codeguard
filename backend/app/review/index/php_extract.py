"""PHP symbol and reference extractor (iterative)."""

import hashlib

from tree_sitter import Node

from app.review.index.languages import language_for
from app.review.index.types import FileIndex, Reference, Symbol, clean_text

_NAME_LIMIT = 255
_SIG_LIMIT = 500
_PATH_LIMIT = 1024

Scope = tuple[tuple[str, str], ...]

_CLASS_TYPES = ("class_declaration", "interface_declaration", "trait_declaration")
_CALL_TYPES = (
    "member_call_expression",
    "nullsafe_member_call_expression",
    "scoped_call_expression",
)


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _simple_name(node: Node | None) -> str | None:
    """Last segment of a name, qualified_name or namespace_name node."""
    if node is None:
        return None
    if node.type == "name":
        return _text(node)
    if node.type in ("qualified_name", "namespace_name"):
        for child in reversed(node.children):
            if child.type == "name":
                return _text(child)
    return None


def extract(path: str, root: Node, src: bytes) -> FileIndex:
    spath = clean_text(path, _PATH_LIMIT)
    symbols: list[Symbol] = []
    refs: list[Reference] = []

    def ref(name: str | None, node: Node, caller: str | None, kind: str) -> None:
        if not name:
            return
        refs.append(
            Reference(
                name=clean_text(name, _NAME_LIMIT),
                line=node.start_point[0] + 1,
                caller=caller,
                kind=kind,
                path=spath,
            )
        )

    def add(node: Node, name: str, qual: str, kind: str, public: bool) -> None:
        signature = ""
        params = node.child_by_field_name("parameters")
        if params is not None:
            signature = _collapse(_text(params))
            ret = node.child_by_field_name("return_type")
            if ret is not None:
                signature += ": " + _collapse(_text(ret))
        body = clean_text(_collapse(_text(node)), 1 << 30)
        symbols.append(
            Symbol(
                name=name,
                qualname=qual,
                kind=kind,
                path=spath,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                signature=clean_text(signature, _SIG_LIMIT),
                body_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                is_public=public,
            )
        )

    stack: list[tuple[Node, Scope]] = [(root, ())]
    while stack:
        node, scope = stack.pop()
        caller = scope[-1][0] if scope else None
        ntype = node.type
        child_scope = scope

        kind: str | None = None
        if ntype in _CLASS_TYPES:
            kind = "class"
        elif ntype == "function_definition":
            kind = "function"
        elif ntype == "method_declaration":
            kind = "method"

        name_node = node.child_by_field_name("name") if kind else None
        if kind and name_node is not None:
            name = clean_text(_text(name_node), _NAME_LIMIT)
            qual = clean_text(f"{caller}.{name}" if caller else name, _NAME_LIMIT)
            if kind == "method":
                mods = [_text(c) for c in node.children if c.type == "visibility_modifier"]
                public = not any(m in ("private", "protected") for m in mods)
            else:
                public = not scope
            add(node, name, qual, kind, public)
            if kind == "class":
                for part in node.children:
                    if part.type in ("base_clause", "class_interface_clause"):
                        for target in part.children:
                            ref(_simple_name(target), target, caller, "extends")
            child_scope = scope + ((qual, kind),)
        elif ntype == "function_call_expression":
            ref(_simple_name(node.child_by_field_name("function")), node, caller, "call")
        elif ntype in _CALL_TYPES:
            ref(_simple_name(node.child_by_field_name("name")), node, caller, "call")
        elif ntype == "object_creation_expression":
            for part in node.children:
                if part.type in ("name", "qualified_name"):
                    ref(_simple_name(part), node, caller, "call")
                    break
        elif ntype == "namespace_use_clause":
            for part in node.children:
                if part.type in ("name", "qualified_name"):
                    ref(_simple_name(part), node, caller, "import")
                    break
            continue

        for child in reversed(node.children):
            stack.append((child, child_scope))

    return FileIndex(
        path=spath,
        language=language_for(path) or "php",
        symbols=symbols,
        references=refs,
        parse_error=root.has_error,
    )
