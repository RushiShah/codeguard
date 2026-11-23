"""Dispatch a file to the extractor for its ecosystem."""

from app.review.index import dart_extract, js_extract, php_extract, py_extract
from app.review.index.languages import ecosystem_for, language_for, parse
from app.review.index.types import FileIndex

_EXTRACTORS = {
    "python": py_extract.extract,
    "js_ts": js_extract.extract,
    "php": php_extract.extract,
    "dart": dart_extract.extract,
}

_BINARY_SNIFF = 8192


def extract_file(path: str, data: bytes) -> FileIndex | None:
    """Index one file; None for an unsupported extension or binary content."""
    language = language_for(path)
    if language is None or b"\x00" in data[:_BINARY_SNIFF]:
        return None
    parsed = parse(path, data)
    if parsed is None:
        return None
    root, has_error = parsed
    result = _EXTRACTORS[ecosystem_for(language)](path, root, data)
    result.parse_error = has_error
    return result
