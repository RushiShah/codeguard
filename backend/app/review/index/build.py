"""In-memory code index built from a snapshot's files."""

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from app.config import Settings
from app.review.index import extract as extract_module
from app.review.index.languages import language_for
from app.review.index.types import FileIndex, Reference, Symbol

_TEST_DIRS = {"tests", "test", "__tests__", "spec", "specs"}
_TEST_FILE = re.compile(
    r"^(test_.*\.py|.*_test\.py|.*\.(test|spec)\.(js|jsx|ts|tsx)|.*Test\.php|.*_test\.dart)$"
)


def is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
        return True
    return bool(_TEST_FILE.match(parts[-1]))


@dataclass
class IndexStats:
    files_indexed: int = 0
    files_skipped_size: int = 0
    files_skipped_limit: int = 0
    files_unreadable: int = 0
    parse_errors: int = 0


@dataclass
class CodeIndex:
    files: dict[str, FileIndex] = field(default_factory=dict)
    stats: IndexStats = field(default_factory=IndexStats)
    _symbols: dict[str, list[Symbol]] = field(default_factory=dict, repr=False)
    _refs: dict[str, list[Reference]] = field(default_factory=dict, repr=False)
    _test_refs: dict[str, list[Reference]] = field(default_factory=dict, repr=False)

    def symbols_named(self, name: str) -> list[Symbol]:
        return list(self._symbols.get(name, ()))

    def references_to(self, name: str) -> list[Reference]:
        return list(self._refs.get(name, ()))

    def test_references_to(self, name: str) -> list[Reference]:
        return list(self._test_refs.get(name, ()))


def build_index(
    read: Callable[[str], bytes],
    files: Iterable[tuple[str, int, bool]],
    settings: Settings,
    priority: set[str] | None = None,
) -> CodeIndex:
    """Index the files in path order; ``priority`` paths (e.g. the changed files) go first
    so the ``max_index_files`` limit never skips them in favour of unchanged files."""
    index = CodeIndex()
    stats = index.stats
    seen: set[str] = set()
    first = priority or set()
    for path, size, is_binary in sorted(files, key=lambda f: (f[0] not in first, f[0])):
        if path in seen:
            continue
        seen.add(path)
        if is_binary or language_for(path) is None:
            continue
        if stats.files_indexed >= settings.max_index_files:
            stats.files_skipped_limit += 1
            continue
        if size > settings.max_index_file_bytes:
            stats.files_skipped_size += 1
            continue
        try:
            data = read(path)
        except Exception:
            stats.files_unreadable += 1
            continue
        if len(data) > settings.max_index_file_bytes:
            stats.files_skipped_size += 1
            continue
        try:
            result = extract_module.extract_file(path, data)
        except Exception:
            stats.parse_errors += 1
            continue
        if result is None:
            continue
        index.files[path] = result
        stats.files_indexed += 1
        if result.parse_error:
            stats.parse_errors += 1

    symbols: dict[str, list[Symbol]] = defaultdict(list)
    refs: dict[str, list[Reference]] = defaultdict(list)
    test_refs: dict[str, list[Reference]] = defaultdict(list)
    for path, fi in index.files.items():
        in_test = is_test_path(path)
        for sym in fi.symbols:
            symbols[sym.name].append(sym)
        for ref in fi.references:
            if ref.kind == "import":
                continue
            refs[ref.name].append(ref)
            if in_test:
                test_refs[ref.name].append(ref)
    index._symbols, index._refs, index._test_refs = dict(symbols), dict(refs), dict(test_refs)
    return index
