import pytest

from app.config import Settings
from app.review.index import build as build_module
from app.review.index.build import CodeIndex, build_index, is_test_path
from app.review.index.extract import extract_file

BS = chr(92)


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def make(files: dict[str, bytes], **kw) -> CodeIndex:
    def read(path: str) -> bytes:
        return files[path]

    entries = [(p, len(d), False) for p, d in files.items()]
    return build_index(read, entries, settings(**kw))


@pytest.mark.parametrize(
    "path",
    [
        "tests/a.py",
        "src/test/a.js",
        "web/__tests__/a.js",
        "spec/a.rb",
        "x/specs/a.ts",
        "Tests/a.py",
        "pkg/test_a.py",
        "pkg/a_test.py",
        "web/a.test.js",
        "web/a.test.jsx",
        "web/a.test.ts",
        "web/a.test.tsx",
        "web/a.spec.js",
        "web/a.spec.tsx",
        "app/FooTest.php",
        "lib/foo_test.dart",
        "tests" + BS + "a.py",
    ],
)
def test_is_test_path_true(path):
    assert is_test_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/latest.py",
        "contest/app.py",
        "src/a.py",
        "src/testing.py",
        "web/a.test.css",
        "app/Foo.php",
        "lib/foo.dart",
        "src/a.py/b.txt",
    ],
)
def test_is_test_path_false(path):
    assert not is_test_path(path)


def test_extract_file_dispatch_and_none():
    assert extract_file("a.py", b"def f():\n    pass\n").language == "python"
    assert extract_file("a.ts", b"function f() {}\n").symbols[0].name == "f"
    assert extract_file("a.txt", b"hello") is None
    assert extract_file("a.py", b"x = 1\x00\n") is None
    late = b"x = 1\n" + b"#" * 9000 + b"\x00"
    assert extract_file("a.py", late) is not None


def test_extract_file_parse_error_flag():
    assert extract_file("a.py", b"def f(:\n").parse_error is True
    assert extract_file("a.py", b"def f():\n    pass\n").parse_error is False


def test_unsupported_and_binary_ignored():
    def read(path):
        return b"def f():\n    pass\n"

    files = [("a.txt", 5, False), ("b.py", 5, True), ("c.py", 18, False)]
    idx = build_index(read, files, settings())
    assert list(idx.files) == ["c.py"]
    s = idx.stats
    assert (s.files_indexed, s.files_skipped_size, s.files_skipped_limit) == (1, 0, 0)
    assert (s.files_unreadable, s.parse_errors) == (0, 0)


def test_oversize_not_read():
    reads = []

    def read(path):
        reads.append(path)
        return b"x = 1\n"

    idx = build_index(read, [("big.py", 5000, False), ("ok.py", 6, False)], settings(max_index_file_bytes=100))
    assert reads == ["ok.py"]
    assert idx.stats.files_skipped_size == 1
    assert idx.stats.files_indexed == 1


def test_read_longer_than_cap_counts_skipped_size():
    idx = build_index(lambda p: b"x = 1\n" * 50, [("a.py", 1, False)], settings(max_index_file_bytes=100))
    assert idx.files == {}
    assert idx.stats.files_skipped_size == 1


def test_limit_sorted_order():
    files = {n: b"x = 1\n" for n in ["d.py", "b.py", "a.py", "c.py"]}
    idx = make(files, max_index_files=2)
    assert sorted(idx.files) == ["a.py", "b.py"]
    assert idx.stats.files_indexed == 2
    assert idx.stats.files_skipped_limit == 2


def test_limit_indexes_priority_paths_first():
    files = {n: b"x = 1\n" for n in ["d.py", "b.py", "a.py", "c.py"]}
    entries = [(p, len(d), False) for p, d in files.items()]
    idx = build_index(
        files.__getitem__, entries, settings(max_index_files=2), priority={"d.py"}
    )
    assert sorted(idx.files) == ["a.py", "d.py"]
    assert idx.stats.files_indexed == 2 and idx.stats.files_skipped_limit == 2


def test_unreadable():
    def read(path):
        if path == "bad.py":
            raise OSError("nope")
        return b"x = 1\n"

    idx = build_index(read, [("bad.py", 1, False), ("good.py", 6, False)], settings())
    assert list(idx.files) == ["good.py"]
    assert idx.stats.files_unreadable == 1


def test_parse_error_indexed_and_counted():
    idx = make({"a.py": b"def f(:\n", "b.py": b"def g():\n    pass\n"})
    assert set(idx.files) == {"a.py", "b.py"}
    assert idx.files["a.py"].parse_error
    assert idx.stats.parse_errors == 1
    assert idx.stats.files_indexed == 2


def test_extractor_exception_counts_as_parse_error(monkeypatch):
    real = build_module.extract_module.extract_file

    def boom(path, data):
        if path == "a.py":
            raise RuntimeError("x")
        return real(path, data)

    monkeypatch.setattr(build_module.extract_module, "extract_file", boom)
    idx = make({"a.py": b"x = 1\n", "b.py": b"x = 1\n"})
    assert list(idx.files) == ["b.py"]
    assert idx.stats.parse_errors == 1
    assert idx.stats.files_indexed == 1


def test_lookups_across_files():
    idx = make(
        {
            "lib/a.py": b"def target():\n    pass\n",
            "lib/b.js": b"function target() {}\nfunction use() { target(); }\n",
            "app/c.py": b"from lib.a import target\n\ndef go():\n    target()\n",
            "tests/test_a.py": b"from lib.a import target\n\ndef test_it():\n    target()\n",
        }
    )
    assert {s.path for s in idx.symbols_named("target")} == {"lib/a.py", "lib/b.js"}
    assert idx.symbols_named("missing") == []
    refs = idx.references_to("target")
    assert all(r.kind != "import" for r in refs)
    assert {r.path for r in refs} == {"lib/b.js", "app/c.py", "tests/test_a.py"}
    test_refs = idx.test_references_to("target")
    assert [r.path for r in test_refs] == ["tests/test_a.py"]
    assert idx.references_to("nothing") == []


def test_duplicate_paths_deduped():
    entries = [("a.py", 6, False), ("a.py", 6, False), ("b.py", 6, False)]
    idx = build_index(lambda p: b"x = 1\n", entries, settings(max_index_files=2))
    assert sorted(idx.files) == ["a.py", "b.py"]
    assert idx.stats.files_indexed == 2
    assert idx.stats.files_skipped_limit == 0


def test_read_any_exception_is_unreadable():
    def read(path):
        if path == "bad.py":
            raise ValueError("boom")
        return b"x = 1\n"

    idx = build_index(read, [("bad.py", 1, False), ("good.py", 6, False)], settings())
    assert list(idx.files) == ["good.py"]
    assert idx.stats.files_unreadable == 1
