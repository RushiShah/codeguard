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


def test_nfc_nfd_names_collide():
    nfc = chr(0xE9) + ".py"
    nfd = "e" + chr(0x301) + ".py"
    assert nfc != nfd
    with pytest.raises(UnsafeArchive):
        read_zip(zip_with_names([nfc, nfd]), BIG, 10)


def lie_about_count(data, declared):
    """Overwrite the classic EOCD entry counts (this-disk and total)."""
    pos = data.rfind(bytes([0x50, 0x4B, 5, 6]))
    out = bytearray(data)
    struct.pack_into("<HH", out, pos + 8, declared, declared)
    return bytes(out)


def many_stored(n):
    return make_zip([(f"f{i}.py", b"x") for i in range(n)], compression=zipfile.ZIP_STORED)


def to_zip64(base, declared):
    body, eocd = base[:-22], base[-22:]
    cd_size, cd_off = struct.unpack("<II", eocd[12:20])
    z64 = struct.pack("<4sQHHIIQQQQ", bytes([0x50, 0x4B, 6, 6]), 44, 45, 45, 0, 0,
                      declared, declared, cd_size, cd_off)
    loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, len(body), 1)
    end = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 0xFFFF, 0xFFFF, cd_size, cd_off, 0)
    return body + z64 + loc + end


def test_lying_declared_count_over_real_entries_rejected_without_parsing(monkeypatch):
    data = lie_about_count(many_stored(200), 1)
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 50)


def test_lying_declared_count_under_limit_still_reads():
    data = lie_about_count(many_stored(5), 1)
    assert len(read_zip(data, BIG, 50)) == 5


def test_zip64_lying_declared_count_rejected_without_parsing(monkeypatch):
    data = to_zip64(many_stored(200), 1)
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 50)


def test_zip64_real_count_under_limit_reads():
    assert len(read_zip(to_zip64(many_stored(5), 5), BIG, 50)) == 5


def test_truncated_central_directory_raises_invalid_archive(monkeypatch):
    base = many_stored(5)
    eocd = base[-22:]
    cd_size, cd_off = struct.unpack("<II", eocd[12:20])
    data = base[: cd_off + cd_size - 10] + eocd
    _no_parse(monkeypatch)
    with pytest.raises(InvalidArchive):
        read_zip(data, BIG, 50)


def test_bad_signature_mid_walk_raises_invalid_archive():
    base = bytearray(many_stored(5))
    cd_off = struct.unpack("<I", bytes(base[-22:])[16:20])[0]
    second = base.index(bytes([0x50, 0x4B, 1, 2]), cd_off + 4)
    base[second] = 0x58
    with pytest.raises(InvalidArchive):
        read_zip(bytes(base), BIG, 50)


def test_cd_range_out_of_bounds_raises_invalid_archive():
    base = bytearray(many_stored(2))
    struct.pack_into("<I", base, len(base) - 22 + 16, 10**8)  # cd offset far past the end
    with pytest.raises(InvalidArchive):
        read_zip(bytes(base), BIG, 50)


def test_prepended_stub_archive_still_reads():
    data = b"#!/bin/sh stub " * 20 + make_zip([("a.py", b"1"), ("b.py", b"2")])
    assert sorted(f.path for f in read_zip(data, BIG, 10)) == ["a.py", "b.py"]


def test_prepended_stub_with_lying_count_rejected_without_parsing(monkeypatch):
    data = b"S" * 300 + lie_about_count(many_stored(200), 1)
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 50)


def cdrec(name, comment_len=0):
    nb = name.encode()
    return struct.pack("<4sHHHHHHIIIHHHHHII", bytes([0x50, 0x4B, 1, 2]), 20, 20, 0, 0, 0, 0, 0, 0, 0,
                       len(nb), 0, comment_len, 0, 0, 0, 0) + nb


def poc_hidden_zip64(n):
    """n real directory records; classic EOCD describes only the last one, whose
    comment is a zip64 EOCD record + locator that zipfile honors without sentinels."""
    huge = b"".join(cdrec(f"f{i}.py") for i in range(n))
    last_len = 46 + len("r.py")
    z64 = struct.pack("<4sQHHIIQQQQ", bytes([0x50, 0x4B, 6, 6]), 44, 45, 45, 0, 0,
                      1, 1, len(huge) + last_len, 0)
    loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, len(huge) + last_len, 1)
    last = cdrec("r.py", comment_len=76) + z64 + loc
    eocd = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 1, 1, len(last), len(huge), 0)
    return huge + last + eocd


def test_hidden_zip64_without_sentinels_rejected_without_parsing(monkeypatch):
    data = poc_hidden_zip64(200)
    _no_parse(monkeypatch)
    with pytest.raises(ZipTooManyEntries):
        read_zip(data, BIG, 50)


def to_zip64_real_classic(base):
    """zip64-form archive whose classic fields hold real values (no sentinels)."""
    body, eocd = base[:-22], base[-22:]
    n, cd_size, cd_off = struct.unpack("<H", eocd[10:12])[0], *struct.unpack("<II", eocd[12:20])
    z64 = struct.pack("<4sQHHIIQQQQ", bytes([0x50, 0x4B, 6, 6]), 44, 45, 45, 0, 0, n, n, cd_size, cd_off)
    loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, len(body), 1)
    end = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, n, n, cd_size, cd_off, 0)
    return body + z64 + loc + end


def test_zip64_form_with_real_classic_values_reads():
    out = read_zip(to_zip64_real_classic(many_stored(3)), BIG, 50)
    assert len(out) == 3


def _with_comment(data, comment):
    return data[:-2] + struct.pack("<H", len(comment)) + comment


def z64_extensible_reloff(n_real=120, ext=200):
    """n_real records, then one record whose comment hides a zip64 record with extensible
    data and a locator (reloff points at the record). The classic EOCD describes only the
    one hidden-in record; patched zipfile would follow reloff and parse everything."""
    huge = b"".join(cdrec(f"f{i}.py") for i in range(n_real))
    z64_len = 56 + ext
    last_len = 46 + len("r.py")
    z64 = struct.pack("<4sQHHIIQQQQ", bytes([0x50, 0x4B, 6, 6]), 44 + ext, 45, 45, 0, 0,
                      1, 1, len(huge) + last_len, 0) + b"E" * ext
    loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, len(huge) + last_len, 1)
    last = cdrec("r.py", comment_len=z64_len + 20) + z64 + loc
    eocd = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 1, 1, last_len + z64_len + 20,
                       len(huge), 0)
    return huge + last + eocd


def test_extensible_zip64_with_reloff_rejected_without_parsing(monkeypatch):
    data = z64_extensible_reloff()
    _no_parse(monkeypatch)
    with pytest.raises(InvalidArchive):
        read_zip(data, BIG, 50)


def test_locator_without_record_at_fixed_offset_is_invalid():
    base = many_stored(3)
    body, eocd = base[:-22], base[-22:]
    loc = struct.pack("<4sIQI", bytes([0x50, 0x4B, 6, 7]), 0, 0, 1)
    with pytest.raises(InvalidArchive):
        read_zip(body + loc + eocd, BIG, 50)


def test_multi_disk_zip64_locator_rejected():
    data = bytearray(to_zip64(many_stored(2), 2))
    loc = data.index(bytes([0x50, 0x4B, 6, 7]))
    struct.pack_into("<I", data, loc + 4, 1)
    with pytest.raises(InvalidArchive):
        read_zip(bytes(data), BIG, 50)


def test_locator_signature_inside_last_record_before_canonical_eocd_rejected():
    # Directory whose final record ends with bytes that look like a zip64 locator: our
    # canonical EOCD would sit right after it, so zipfile could be steered. Fail closed.
    loc_sig = bytes([0x50, 0x4B, 6, 7])
    comment = loc_sig + b"x" * 16
    huge = cdrec("a.py", comment_len=len(comment)) + comment
    eocd = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 1, 1, len(huge), 0, 0)
    with pytest.raises(InvalidArchive):
        read_zip(huge + eocd, BIG, 50)


def test_comment_of_max_length_reads():
    data = _with_comment(make_zip([("a.py", b"1")]), b"c" * 65535)
    assert [f.path for f in read_zip(data, BIG, 10)] == ["a.py"]


def test_zip64_archive_still_reads_after_canonicalization():
    assert len(read_zip(to_zip64(many_stored(3), 3), BIG, 50)) == 3


def _fake_eocd_in_comment():
    fake = struct.pack("<4sHHHHIIH", bytes([0x50, 0x4B, 5, 6]), 0, 0, 0, 0, 0, 0, 0)
    return _with_comment(many_stored(4), b"hi" + fake)


def _multiple_eocds():
    return many_stored(2) + many_stored(3)


def _crafted_archives():
    """name -> (archive, expected) where expected is "reads" or "rejects"."""
    return {
        "classic": (many_stored(4), "reads"),
        "empty": (make_zip([]), "reads"),
        "classic_comment": (_with_comment(many_stored(4), b"hello"), "reads"),
        "zip64_sentinel": (to_zip64(many_stored(4), 4), "reads"),
        "zip64_real_classic": (to_zip64_real_classic(many_stored(4)), "reads"),
        "stub_classic": (b"STUB" * 50 + many_stored(4), "reads"),
        "stub_zip64": (b"STUB" * 50 + to_zip64(many_stored(4), 4), "reads"),
        "fake_eocd_in_comment": (_fake_eocd_in_comment(), "reads"),
        "multiple_eocds": (_multiple_eocds(), "reads"),
        "lying_count": (lie_about_count(many_stored(30), 1), "reads"),
        "hidden_zip64": (poc_hidden_zip64(60), "rejects"),
        "z64_extensible": (z64_extensible_reloff(60), "rejects"),
    }


@pytest.mark.parametrize("case", sorted(_crafted_archives()))
def test_zipfile_parses_exactly_the_walked_directory(case):
    from app.ingestion.zip_source import _canonicalize

    data, expected = _crafted_archives()[case]
    try:
        canon, walked = _canonicalize(data, 1000)
    except (InvalidArchive, ZipTooManyEntries):
        assert expected == "rejects", f"{case} wrongly rejected"
        return
    assert expected == "reads", f"{case} wrongly accepted"
    # extra invariant: zipfile parses exactly what we counted
    assert len(zipfile.ZipFile(io.BytesIO(canon)).infolist()) == walked


def _cdrec_with_comment(name, comment):
    nb = name.encode()
    return struct.pack("<4sHHHHHHIIIHHHHHII", bytes([0x50, 0x4B, 1, 2]), 20, 20, 0, 0, 0, 0, 0, 0, 0,
                       len(nb), 0, len(comment), 0, 0, 0, 0) + nb + comment


def zip64_tail_fake_locator(n_hidden=100):
    """Real zip64 archive whose single last record's comment ends with a fake zip64
    record + locator. Without the ambiguous-locator guard our canonical EOCD would sit
    right after that fake pair and a zipfile that honors it parses the hidden records."""
    sig_eocd, sig64, sigloc = (bytes([0x50, 0x4B, 5, 6]), bytes([0x50, 0x4B, 6, 6]), bytes([0x50, 0x4B, 6, 7]))
    hidden = b"".join(cdrec(f"h{i}.py") for i in range(n_hidden))
    lastlen = 46 + len("r.py") + 76
    fake_size = len(hidden) + lastlen - 76
    reloff = len(hidden) + 50
    fake_z64 = struct.pack("<4sQHHIIQQQQ", sig64, 44, 45, 45, 0, 0, n_hidden + 1, n_hidden + 1,
                           fake_size, reloff - fake_size)
    fake_loc = struct.pack("<4sIQI", sigloc, 0, reloff, 1)
    last = _cdrec_with_comment("r.py", fake_z64 + fake_loc)
    assert len(last) == lastlen
    real_z64 = struct.pack("<4sQHHIIQQQQ", sig64, 44, 45, 45, 0, 0, 1, 1, len(last), len(hidden))
    real_loc = struct.pack("<4sIQI", sigloc, 0, len(hidden) + len(last), 1)
    end = struct.pack("<4sHHHHIIH", sig_eocd, 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    return hidden + last + real_z64 + real_loc + end


def test_zip64_ambiguous_locator_in_directory_tail_rejected_without_parsing(monkeypatch):
    data = zip64_tail_fake_locator()
    _no_parse(monkeypatch)
    with pytest.raises(InvalidArchive, match="ambiguous zip64 locator"):
        read_zip(data, BIG, 50)


def test_400_char_path_read():
    path = "/".join(["d" * 100] * 3 + ["f" * 96])
    assert len(path) == 399
    assert sorted(f.path for f in read([(path, b"x"), ("top.txt", b"y")])) == sorted([path, "top.txt"])


def test_1025_char_path_rejected():
    path = "/".join(["d" * 200] * 5 + ["e" * 20])
    assert len(path) == 1025
    with pytest.raises(UnsafeArchive):
        read([(path, b"x")])
