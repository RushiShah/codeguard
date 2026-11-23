"""JavaScript / TypeScript / TSX symbol and reference extractor (iterative)."""

import hashlib

from tree_sitter import Node

from app.review.index.languages import language_for, walk
from app.review.index.types import FileIndex, Reference, Symbol, clean_text

_NAME_LIMIT = 255
_SIG_LIMIT = 500
_PATH_LIMIT = 1024

Scope = tuple[tuple[str, str], ...]

_FUNC_VALUES = ("arrow_function", "function_expression", "function")
_CLASS_TYPES = ("class_declaration", "abstract_class_declaration")
_FUNC_DECLS = ("function_declaration", "generator_function_declaration")


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _last_name(node: Node | None) -> str | None:
    """Simple name of an identifier or the property of a member expression."""
    if node is None:
        return None
    if node.type in ("identifier", "type_identifier"):
        return _text(node)
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return _text(prop) if prop is not None else None
    return None


def _exported_names(root: Node) -> set[str]:
    """Names listed via ``export { a, b }`` or ``export default name``."""
    names: set[str] = set()
    for node in walk(root):
        if node.type != "export_statement":
            continue
        for child in node.children:
            if child.type == "export_clause":
                for spec in child.children:
                    if spec.type == "export_specifier":
                        n = spec.child_by_field_name("name")
                        if n is not None and n.type == "identifier":
                            names.add(_text(n))
        value = node.child_by_field_name("value")
        if value is not None and value.type == "identifier":
            names.add(_text(value))
    return names


def _under_export(node: Node) -> bool:
    parent = node.parent
    if parent is not None and parent.type in ("lexical_declaration", "variable_declaration"):
        parent = parent.parent
    return parent is not None and parent.type == "export_statement"


def extract(path: str, root: Node, src: bytes) -> FileIndex:
    spath = clean_text(path, _PATH_LIMIT)
    language = language_for(path) or "javascript"
    symbols: list[Symbol] = []
    refs: list[Reference] = []
    listed = _exported_names(root)
    exported_classes: set[str] = set()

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

    def add(
        node: Node, name: str, qual: str, kind: str, sig_node: Node | None, public: bool
    ) -> None:
        signature = ""
        if sig_node is not None:
            params = sig_node.child_by_field_name("parameters") or sig_node.child_by_field_name(
                "parameter"
            )
            if params is not None:
                signature = _collapse(_text(params))
            ret = sig_node.child_by_field_name("return_type")
            if ret is not None:
                signature += _collapse(_text(ret))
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

    def _extends(heritage: Node, caller: str | None) -> None:
        for part in heritage.children:
            if part.type == "extends_clause":
                for value in part.children_by_field_name("value"):
                    ref(_last_name(value), value, caller, "extends")
            elif part.type in ("identifier", "member_expression"):
                ref(_last_name(part), part, caller, "extends")

    stack: list[tuple[Node, Scope]] = [(root, ())]
    while stack:
        node, scope = stack.pop()
        caller = scope[-1][0] if scope else None
        ntype = node.type
        child_scope = scope
        top = not scope

        defn: tuple[str, str, Node | None, bool] | None = None  # name, kind, sig, public
        if ntype in _CLASS_TYPES or ntype in _FUNC_DECLS:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = clean_text(_text(name_node), _NAME_LIMIT)
                public = (_under_export(node) or name in listed) if top else False
                is_class = ntype in _CLASS_TYPES
                defn = (name, "class" if is_class else "function", None if is_class else node, public)
        elif ntype == "method_definition":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = clean_text(_text(name_node), _NAME_LIMIT)
                in_exported_class = bool(
                    scope and scope[-1][1] == "class" and scope[-1][0] in exported_classes
                )
                public = in_exported_class and not name.startswith(("_", "#"))
                defn = (name, "method", node, public)
        elif ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and value is not None
                and value.type in _FUNC_VALUES
            ):
                name = clean_text(_text(name_node), _NAME_LIMIT)
                public = (_under_export(node.parent or node) or name in listed) if top else False
                defn = (name, "function", value, public)

        if defn is not None:
            name, kind, sig_node, public = defn
            qual = clean_text(f"{caller}.{name}" if caller else name, _NAME_LIMIT)
            add(node, name, qual, kind, sig_node, public)
            if kind == "class":
                if public:
                    exported_classes.add(qual)
                for part in node.children:
                    if part.type == "class_heritage":
                        _extends(part, caller)
            child_scope = scope + ((qual, kind),)
        elif ntype == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type in ("identifier", "member_expression"):
                ref(_last_name(fn), node, caller, "call")
        elif ntype == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and ctor.type in ("identifier", "member_expression"):
                ref(_last_name(ctor), node, caller, "call")
        elif ntype == "import_statement":
            for clause in node.children:
                if clause.type != "import_clause":
                    continue
                for part in clause.children:
                    if part.type == "identifier":
                        ref(_text(part), node, caller, "import")
                    elif part.type == "named_imports":
                        for spec in part.children:
                            if spec.type == "import_specifier":
                                n = spec.child_by_field_name("name")
                                if n is not None and n.type == "identifier":
                                    ref(_text(n), node, caller, "import")
            continue

        for child in reversed(node.children):
            stack.append((child, child_scope))

    return FileIndex(
        path=spath,
        language=language,
        symbols=symbols,
        references=refs,
        parse_error=root.has_error,
    )
