import io
import stat
import struct
import unicodedata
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


_SIG_EOCD = bytes([0x50, 0x4B, 5, 6])
_SIG_ZIP64_EOCD = bytes([0x50, 0x4B, 6, 6])
_EOCD_LEN = 22
_MAX_COMMENT = 0xFFFF
_NAME_REPR_MAX = 200


def _show(name: str) -> str:
    r = repr(name)
    return r if len(r) <= _NAME_REPR_MAX else r[:_NAME_REPR_MAX] + "..."


_SIG_ZIP64_LOC = bytes([0x50, 0x4B, 6, 7])
_SIG_CDIR = bytes([0x50, 0x4B, 1, 2])
_ZIP64_EOCD_LEN = 56
_ZIP64_LOC_LEN = 20
_CDIR_FIXED = 46


def _precheck_entry_count(archive: bytes, max_entries: int) -> None:
    """Bound the entry count before zipfile parses the central directory.

    zipfile ignores the declared count and loops on the directory size, so the
    declared count is only a cheap first gate; we also walk the directory records
    ourselves with the same offset arithmetic zipfile uses.
    """
    n = len(archive)
    pos = archive.rfind(_SIG_EOCD, max(0, n - _EOCD_LEN - _MAX_COMMENT))
    if pos < 0 or pos + _EOCD_LEN > n:
        raise InvalidArchive("end of central directory record not found")
    total = struct.unpack_from("<H", archive, pos + 10)[0]
    size_cd, offset_cd = struct.unpack_from("<II", archive, pos + 12)
    shift = 0
    if total == 0xFFFF or size_cd == 0xFFFFFFFF or offset_cd == 0xFFFFFFFF:
        loc = pos - _ZIP64_LOC_LEN
        z64 = loc - _ZIP64_EOCD_LEN
        if z64 >= 0 and archive[loc : loc + 4] == _SIG_ZIP64_LOC and archive[z64 : z64 + 4] == _SIG_ZIP64_EOCD:
            total, size_cd, offset_cd = struct.unpack_from("<QQQ", archive, z64 + 32)
            shift = _ZIP64_EOCD_LEN + _ZIP64_LOC_LEN
    if total > max_entries:
        raise ZipTooManyEntries(f"archive declares {total} entries (limit {max_entries})")

    # Same arithmetic as zipfile._RealGetContents (handles prepended data).
    start = pos - shift - size_cd
    if start < 0 or offset_cd > start:
        raise InvalidArchive("central directory out of range")
    end = start + size_cd
    if end > n:
        raise InvalidArchive("central directory out of range")
    p = start
    count = 0
    while p < end:
        if p + _CDIR_FIXED > end or archive[p : p + 4] != _SIG_CDIR:
            raise InvalidArchive("malformed central directory")
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", archive, p + 28)
        p += _CDIR_FIXED + name_len + extra_len + comment_len
        if p > end:
            raise InvalidArchive("central directory record overruns directory")
        count += 1
        if count > max_entries:
            raise ZipTooManyEntries(f"archive has more than {max_entries} entries")


def read_zip(archive: bytes, max_bytes: int, max_entries: int) -> list[RawFile]:
    _precheck_entry_count(archive, max_entries)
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
    file_keys: set[str] = set()
    dir_keys: set[str] = set()  # directories, explicit or implied by a file's parents
    for info in infos:
        is_dir = info.is_dir()
        path = safe_path(info.filename.rstrip("/") if is_dir else info.filename)
        if path is None:
            raise UnsafeArchive(f"unsafe entry name: {_show(info.filename)}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise UnsafeArchive(f"symlink entry not allowed: {_show(info.filename)}")
        if info.flag_bits & 0x1:
            raise InvalidArchive(f"encrypted entry not supported: {_show(info.filename)}")
        key = unicodedata.normalize("NFC", path).casefold()
        parts = key.split("/")
        dir_keys.update("/".join(parts[:i]) for i in range(1, len(parts) if not is_dir else len(parts) + 1))
        if not is_dir:
            if key in file_keys:
                raise UnsafeArchive(f"duplicate entry path: {_show(path)}")
            file_keys.add(key)
        entries.append((path, info))
    clash = file_keys & dir_keys
    if clash:
        raise UnsafeArchive(f"file/directory path clash: {_show(sorted(clash)[0])}")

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
        # Cap on actual bytes read. Defense in depth: zipfile already enforces the header
        # size (CRC failure), so this is not reachable with a forged header today.
        with zf.open(info) as fh:
            data = fh.read(remaining + 1)
        if len(data) > remaining:
            raise ZipTooLarge(f"archive exceeds {max_bytes} bytes when extracted")
        remaining -= len(data)
        files.append(RawFile(path=path[strip:], data=data))
    return files
