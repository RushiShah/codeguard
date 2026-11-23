"""Python symbol and reference extractor (tree-sitter, iterative)."""

import hashlib

from tree_sitter import Node

from app.review.index.types import FileIndex, Reference, Symbol, clean_text

_NAME_LIMIT = 255
_SIG_LIMIT = 500
_PATH_LIMIT = 1024

Scope = tuple[tuple[str, str], ...]


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _last_name(node: Node) -> str | None:
    """Final simple name of an identifier / dotted_name / attribute node."""
    if node.type == "identifier":
        return _text(node)
    if node.type == "attribute":
        attr = node.child_by_field_name("attribute")
        return _text(attr) if attr is not None else None
    if node.type == "dotted_name":
        ids = [c for c in node.children if c.type == "identifier"]
        return _text(ids[-1]) if ids else None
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

    # Each entry carries the enclosing-definition scope, innermost last,
    # as (qualname, kind) pairs.
    stack: list[tuple[Node, Scope]] = [(root, ())]
    while stack:
        node, scope = stack.pop()
        caller = scope[-1][0] if scope else None
        ntype = node.type
        child_scope = scope

        if ntype in ("function_definition", "class_definition"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = clean_text(_text(name_node), _NAME_LIMIT)
                qual = clean_text(f"{caller}.{name}" if caller else name, _NAME_LIMIT)
                signature = ""
                if ntype == "class_definition":
                    kind = "class"
                    bases = node.child_by_field_name("superclasses")
                    if bases is not None:
                        for base in bases.children:
                            if base.type in ("identifier", "attribute"):
                                ref(_last_name(base), base, caller, "extends")
                else:
                    kind = "method" if scope and scope[-1][1] == "class" else "function"
                    params = node.child_by_field_name("parameters")
                    if params is not None:
                        signature = _collapse(_text(params))
                    ret = node.child_by_field_name("return_type")
                    if ret is not None:
                        signature += " -> " + _collapse(_text(ret))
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
                        is_public=not name.startswith("_"),
                    )
                )
                child_scope = scope + ((qual, kind),)
        elif ntype == "call":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type in ("identifier", "attribute"):
                ref(_last_name(fn), node, caller, "call")
        elif ntype in ("import_statement", "import_from_statement"):
            for item in node.children_by_field_name("name"):
                target = (
                    item.child_by_field_name("name") if item.type == "aliased_import" else item
                )
                if target is not None:
                    ref(_last_name(target), node, caller, "import")
            continue

        for child in reversed(node.children):
            stack.append((child, child_scope))

    return FileIndex(
        path=spath, language="python", symbols=symbols, references=refs, parse_error=False
    )
