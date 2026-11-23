"""Tree-sitter parser loader and iterative tree walk.

Parsers are created lazily and cached per language in a module dict.
tree-sitter parsers are not thread-safe; the worker is single-threaded,
so sharing them here is safe.
"""

from collections.abc import Callable, Iterator
from pathlib import PurePosixPath

import tree_sitter_dart
import tree_sitter_javascript
import tree_sitter_php
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

_EXTENSIONS = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".php": "php",
    ".dart": "dart",
}

_ECOSYSTEMS = {
    "python": "python",
    "javascript": "js_ts",
    "typescript": "js_ts",
    "tsx": "js_ts",
    "php": "php",
    "dart": "dart",
}

_LANGUAGE_FACTORIES: dict[str, Callable[[], object]] = {
    "python": tree_sitter_python.language,
    "javascript": tree_sitter_javascript.language,
    "typescript": tree_sitter_typescript.language_typescript,
    "tsx": tree_sitter_typescript.language_tsx,
    "php": tree_sitter_php.language_php,
    "dart": tree_sitter_dart.language,
}

_parsers: dict[str, Parser] = {}


def language_for(path: str) -> str | None:
    """Map a file path to a supported language by lower-cased extension."""
    return _EXTENSIONS.get(PurePosixPath(path.replace("\\", "/")).suffix.lower())


def ecosystem_for(language: str) -> str:
    return _ECOSYSTEMS[language]


def _parser(language: str) -> Parser:
    parser = _parsers.get(language)
    if parser is None:
        parser = Parser(Language(_LANGUAGE_FACTORIES[language]()))
        _parsers[language] = parser
    return parser


def parse(path: str, data: bytes) -> tuple[Node, bool] | None:
    """Parse ``data`` as the language of ``path``; None if unsupported.

    Returns ``(root_node, has_error)``. Never raises on arbitrary bytes.
    """
    language = language_for(path)
    if language is None:
        return None
    tree = _parser(language).parse(data)
    return tree.root_node, tree.root_node.has_error


def walk(root: Node) -> Iterator[Node]:
    """Iterative pre-order traversal (safe on arbitrarily deep trees)."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))
