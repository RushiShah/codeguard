import io
import struct
import warnings
import zipfile

import pytest

from app.ingestion.zip_source import (
    InvalidArchive,
    IngestError,
    RawFile,
    UnsafeArchive,
    ZipTooLarge,
    ZipTooManyEntries,
    read_zip,
)

BIG = 10**8


def make_zip(entries, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def read(entries, **kw):
    return read_zip(make_zip(entries), kw.get("max_bytes", BIG), kw.get("max_entries", 1000))


def test_hierarchy():
    assert issubclass(ZipTooLarge, IngestError)
    assert issubclass(UnsafeArchive, IngestError)
    assert issubclass(InvalidArchive, IngestError)
    assert issubclass(ZipTooManyEntries, IngestError)


def test_reads_files():
    out = read([("a.py", b"x=1"), ("d/b.py", b"y=2")])
    assert sorted((f.path, f.data) for f in out) == [("a.py", b"x=1"), ("d/b.py", b"y=2")]
    assert isinstance(out[0], RawFile)


def test_strips_single_root_folder():
    out = read([("proj/a.py", b"1"), ("proj/sub/b.py", b"2")])
    assert sorted(f.path for f in out) == ["a.py", "sub/b.py"]


def test_not_stripped_with_two_top_level_items():
    out = read([("proj/a.py", b"1"), ("README.md", b"2")])
    assert sorted(f.path for f in out) == ["README.md", "proj/a.py"]


def test_directory_entries_omitted():
    out = read([("proj/", b""), ("proj/a.py", b"1")])
    assert [f.path for f in out] == ["a.py"]


@pytest.mark.parametrize("name", ["../x", "a/../../x", "/etc/x", chr(92) + "x", "..%sx" % chr(92), "C:%sx" % chr(92), "a/../x"])
def test_rejects_unsafe_names(name):
    with pytest.raises(UnsafeArchive):
        read([(name, b"x")])


def test_rejects_symlink_entry():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        zi = zipfile.ZipInfo("link")
        zi.create_system = 3
        zi.external_attr = (0o120777 << 16)
        z.writestr(zi, "/etc/passwd")
    with pytest.raises(UnsafeArchive):
        read_zip(buf.getvalue(), BIG, 10)


def test_rejects_duplicate_normalized_paths():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.py", "1")
        with pytest.warns(UserWarning, match="Duplicate name"):
            z.writestr("a.py", "2")
    with pytest.raises(UnsafeArchive):
        read_zip(buf.getvalue(), BIG, 10)


def zip_with_names(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            zi = zipfile.ZipInfo("placeholder")
            zi.filename = n  # bypass ZipInfo's os.sep normalization
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                z.writestr(zi, b"x")
    return buf.getvalue()


BS = chr(92)


@pytest.mark.parametrize(
    "names",
    [
        ["a/b.py", "a" + BS + "b.py"],
        ["./a.py", "a.py"],
        ["A.py", "a.py"],
        ["a.py", "A.PY"],
        ["a", "a/b"],
        ["a/b", "a"],
        ["a/", "a"],
        ["x/a", "x/a/b/c"],
    ],
)
def test_rejects_colliding_paths(names):
    with pytest.raises(UnsafeArchive):
        read_zip(zip_with_names(names), BIG, 10)


@pytest.mark.parametrize("name", ["a.", "a ", "ab:c.py", "CON", "x/nul.txt", "a" + chr(1) + "b", "q?x"])
def test_rejects_windows_unsafe_names(name):
    with pytest.raises(UnsafeArchive):
        read_zip(zip_with_names([name]), BIG, 10)


def test_unsafe_entry_message_is_repr_escaped():
    with pytest.raises(UnsafeArchive) as ei:
        read_zip(zip_with_names(["bad" + chr(10) + "name" + chr(27) + "x/../y"]), BIG, 10)
    msg = str(ei.value)
    assert "bad" in msg and chr(10) not in msg and chr(27) not in msg


def eocd_only_zip(total_entries, zip64):
    """A tiny archive whose end-of-central-directory record claims total_entries."""
    base = make_zip([("a.txt", b"1")])
    body, eocd = base[:-22], base[-22:]
    cd_size, cd_off = struct.unpack("<II", eocd[12:20])
    if zip64:
        rec_off = len(body)
        z64 = struct.pack("<4sQHHIIQQQQ", bytes([0x50, 0x4B, 6, 6]), 44, 45, 45, 0, 0,
                          total_entries, total_entries, cd_size, cd_off)
        loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, rec_off, 1)
        end = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 0xFFFF, 0xFFFF, cd_size, cd_off, 0)
        return body + z64 + loc + end
    end = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, total_entries, total_entries,
                      cd_size, cd_off, 0)
    return body + end


def _no_parse(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ZipFile must not be constructed")

    monkeypatch.setattr(zipfile, "ZipFile", boom)


def test_eocd_precheck_zip64_rejects_without_parsing(monkeypatch):
    data = eocd_only_zip(300_000, zip64=True)
    assert len(data) < 500
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 50_000)


def test_eocd_precheck_classic_rejects_without_parsing(monkeypatch):
    data = eocd_only_zip(60_000, zip64=False)
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 1000)


def test_zip64_archive_under_limit_still_reads():
    data = eocd_only_zip(1, zip64=True)
    assert [f.path for f in read_zip(data, BIG, 10)] == ["a.txt"]


def test_missing_eocd_raises_invalid_archive():
    data = make_zip([("a.txt", b"1")])[:-22]
    with pytest.raises(InvalidArchive):
        read_zip(data, BIG, 10)


def test_rejects_too_many_entries():
    with pytest.raises(ZipTooManyEntries):
        read([(f"f{i}.py", b"x") for i in range(5)], max_entries=4)


def test_rejects_declared_size_over_limit():
    data = make_zip([("a.txt", b"0" * 10_000)])  # compresses tiny
    assert len(data) < 1000
    with pytest.raises(ZipTooLarge):
        read_zip(data, 5000, 10)


def test_rejects_cumulative_declared_size_over_limit():
    with pytest.raises(ZipTooLarge):
        read([("a", b"0" * 600), ("b", b"0" * 600)], max_bytes=1000)


def test_forged_header_cannot_bypass_limit():
    data = bytearray(make_zip([("a.txt", b"0" * 100_000)]))
    # forge file_size to 10 in both the local header and central directory
    real = struct.pack("<I", 100_000)
    fake = struct.pack("<I", 10)
    assert data.count(real) == 2
    data = bytes(data).replace(real, fake)
    # zipfile itself enforces the header size (CRC failure) and our read is capped too;
    # either way the forged header must not yield the full 100 KB.
    with pytest.raises((ZipTooLarge, InvalidArchive)):
        read_zip(data, 5000, 10)


def test_nested_zip_is_kept_as_file_not_extracted():
    inner = make_zip([("inner.py", b"x")])
    out = read([("a.py", b"1"), ("nested.zip", inner)])
    nested = next(f for f in out if f.path == "nested.zip")
    assert nested.data == inner
    assert len(out) == 2


def test_empty_zip_returns_empty_list():
    assert read_zip(make_zip([]), BIG, 10) == []


def test_not_a_zip_raises_invalid_archive():
    with pytest.raises(InvalidArchive):
        read_zip(b"this is not a zip", BIG, 10)


def test_non_utf8_filename_does_not_crash():
    raw = make_zip([("cafX.py", b"1")]).replace(b"cafX.py", b"caf" + bytes([0xE9]) + b".py")
    out = read_zip(raw, BIG, 10)  # decoded as cp437, never a crash
    assert len(out) == 1
    assert out[0].data == b"1"


def test_encrypted_entry_raises_invalid_archive():
    data = bytearray(make_zip([("a.py", b"secret")]))
    local = data.index(bytes([0x50, 0x4B, 3, 4]))
    central = data.index(bytes([0x50, 0x4B, 1, 2]))
    data[local + 6] |= 0x1  # general-purpose flag bit 0 = encrypted
    data[central + 8] |= 0x1
    with pytest.raises(InvalidArchive):
        read_zip(bytes(data), BIG, 10)


def test_corrupt_data_raises_invalid_archive():
    data = bytearray(make_zip([("a.py", b"hello world" * 100)]))
    data[40] ^= 0xFF
    with pytest.raises(InvalidArchive):
        read_zip(bytes(data), BIG, 10)
