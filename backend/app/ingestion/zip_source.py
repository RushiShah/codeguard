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


def _canonicalize(archive: bytes, max_entries: int) -> tuple[bytes, int]:
    """Return (canon, entry_count): an archive zipfile will parse as exactly the directory we walked.

    We interpret the end-of-central-directory ourselves and strictly (any ambiguity is
    InvalidArchive), count the records with struct, then rebuild the archive as
    everything up to the end of the directory plus our own 22-byte classic EOCD.
    zipfile never sees the original EOCD, zip64 record, locator or comment, so its own
    (version-dependent) EOCD logic cannot be steered to a different directory.
    """
    n = len(archive)
    pos = archive.rfind(_SIG_EOCD, max(n - _MAX_COMMENT - _EOCD_LEN, 0))
    if pos < 0 or pos + _EOCD_LEN > n:
        raise InvalidArchive("end of central directory record not found")
    total = struct.unpack_from("<H", archive, pos + 10)[0]
    size_cd, offset_cd = struct.unpack_from("<II", archive, pos + 12)
    shift = 0
    if pos >= _ZIP64_LOC_LEN and archive[pos - _ZIP64_LOC_LEN : pos - _ZIP64_LOC_LEN + 4] == _SIG_ZIP64_LOC:
        _sig, diskno, _reloff, disks = struct.unpack_from("<4sIQI", archive, pos - _ZIP64_LOC_LEN)
        if diskno != 0 or disks > 1:
            raise InvalidArchive("multi-disk archives are not supported")
        z64 = pos - _ZIP64_LOC_LEN - _ZIP64_EOCD_LEN
        if z64 < 0 or archive[z64 : z64 + 4] != _SIG_ZIP64_EOCD:
            raise InvalidArchive("unsupported zip64 layout")
        total, size_cd, offset_cd = struct.unpack_from("<QQQ", archive, z64 + 32)
        shift = _ZIP64_EOCD_LEN + _ZIP64_LOC_LEN
    if total > max_entries:
        raise ZipTooManyEntries(f"archive declares {total} entries (limit {max_entries})")
    if size_cd > 0xFFFFFFFF or offset_cd > 0xFFFFFFFF:
        raise InvalidArchive("central directory size/offset out of range")
    start = pos - shift - size_cd
    if start < 0:
        raise InvalidArchive("bad offset for central directory")
    end = start + size_cd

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

    # zipfile (some versions) honors a zip64 locator found 20 bytes before the EOCD even
    # without sentinels; our directory bytes must not be able to fake one there.
    probe = max(end - _ZIP64_LOC_LEN, 0)
    if archive[probe : probe + 4] == _SIG_ZIP64_LOC:
        raise InvalidArchive("ambiguous zip64 locator in central directory")

    eocd = struct.pack("<4sHHHHIIH", _SIG_EOCD, 0, 0, min(count, 0xFFFF), min(count, 0xFFFF),
                       size_cd, offset_cd, 0)
    # Single copy: the memoryview slice is free, join allocates canon once (archive is
    # already in memory and capped by max_zip_bytes).
    return b"".join((memoryview(archive)[:end], eocd)), count


def read_zip(archive: bytes, max_bytes: int, max_entries: int) -> list[RawFile]:
    canon, _count = _canonicalize(archive, max_entries)
    try:
        with zipfile.ZipFile(io.BytesIO(canon)) as zf:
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
