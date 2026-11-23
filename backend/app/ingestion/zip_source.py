import io
import stat
import zipfile
import zlib

from app.ingestion.errors import (
    IngestError,
    InvalidArchive,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
)
from app.ingestion.paths import safe_path
from app.ingestion.types import RawFile

__all__ = [
    "IngestError",
    "InvalidArchive",
    "RawFile",
    "UnsafeArchive",
    "ZipTooLarge",
    "ZipTooManyEntries",
    "read_zip",
]


def read_zip(archive: bytes, max_bytes: int, max_entries: int) -> list[RawFile]:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            return _read(zf, max_bytes, max_entries)
    except IngestError:
        raise
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error, OSError, ValueError) as exc:
        # RuntimeError covers encrypted entries; NotImplementedError unsupported compression.
        raise InvalidArchive(f"invalid zip archive: {type(exc).__name__}") from exc


def _read(zf: zipfile.ZipFile, max_bytes: int, max_entries: int) -> list[RawFile]:
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ZipTooManyEntries(f"archive has {len(infos)} entries (limit {max_entries})")
    if sum(i.file_size for i in infos) > max_bytes:
        raise ZipTooLarge(f"declared uncompressed size exceeds {max_bytes} bytes")

    entries: list[tuple[str, zipfile.ZipInfo]] = []
    seen: set[str] = set()
    for info in infos:
        is_dir = info.is_dir()
        path = safe_path(info.filename.rstrip("/") if is_dir else info.filename)
        if path is None:
            raise UnsafeArchive(f"unsafe entry name: {info.filename!r}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise UnsafeArchive(f"symlink entry not allowed: {info.filename!r}")
        if info.flag_bits & 0x1:
            raise InvalidArchive(f"encrypted entry not supported: {info.filename!r}")
        if path in seen:
            raise UnsafeArchive(f"duplicate entry path: {path!r}")
        seen.add(path)
        entries.append((path, info))

    # Strip a single common root folder, only when every entry lives under it.
    strip = 0
    if entries:
        roots = {p.split("/", 1)[0] for p, _ in entries}
        if len(roots) == 1 and all("/" in p for p, i in entries if not i.is_dir()) and all(
            p != next(iter(roots)) or i.is_dir() for p, i in entries
        ):
            strip = len(next(iter(roots))) + 1

    files: list[RawFile] = []
    remaining = max_bytes
    for path, info in entries:
        if info.is_dir():
            continue
        # Cap on actual bytes read: never trust the declared size.
        with zf.open(info) as fh:
            data = fh.read(remaining + 1)
        if len(data) > remaining:
            raise ZipTooLarge(f"archive exceeds {max_bytes} bytes when extracted")
        remaining -= len(data)
        files.append(RawFile(path=path[strip:], data=data))
    return files
