from app.review.index.changes import ChangedSymbol, FileChange, find_changed_symbols
from app.review.index.extract import extract_file
from app.review.index.types import FileIndex, Symbol


def sym(qn, path="a.py", start=1, end=3, sig="()", h="h", public=True, kind="function"):
    return Symbol(qn.split(".")[-1], qn, kind, path, start, end, sig, h, public)


def fi(path, *symbols):
    return FileIndex(path, "python", list(symbols), [], False)


def fc(path, status="modified", prev=None, ranges=None):
    return FileChange(path, prev, status, ranges or [])


def summary(res):
    return [(r.path, r.qualname, r.change) for r in res]


def test_added_file_all_added():
    head = {"a.py": fi("a.py", sym("f"), sym("g", start=5, end=6))}
    res = find_changed_symbols(head, {}, [fc("a.py", "added")])
    assert summary(res) == [("a.py", "f", "added"), ("a.py", "g", "added")]


def test_removed_file_all_removed_from_base():
    base = {"a.py": fi("a.py", sym("f", start=2, end=4, public=False))}
    res = find_changed_symbols({}, base, [fc("a.py", "removed")])
    assert res == [ChangedSymbol("f", "f", "function", "a.py", "removed", False, 2, 4)]


def test_removed_file_base_unavailable():
    assert find_changed_symbols({}, {}, [fc("a.py", "removed")]) == []
    assert find_changed_symbols({}, {"a.py": None}, [fc("a.py", "removed")]) == []


def test_compare_added_removed_modified_signature():
    base = {
        "a.py": fi(
            "a.py",
            sym("same"),
            sym("gone", start=10, end=11),
            sym("body", h="old"),
            sym("sig", sig="(a)", h="old"),
        )
    }
    head = {
        "a.py": fi(
            "a.py",
            sym("same"),
            sym("new", start=20, end=21),
            sym("body", h="new", start=4, end=5),
            sym("sig", sig="(a, b)", h="new", start=6, end=7),
        )
    }
    res = find_changed_symbols(head, base, [fc("a.py")])
    assert {(r.qualname, r.change) for r in res} == {
        ("gone", "removed"),
        ("new", "added"),
        ("body", "modified"),
        ("sig", "signature_changed"),
    }
    gone = next(r for r in res if r.qualname == "gone")
    assert (gone.start_line, gone.end_line) == (10, 11)


def test_unchanged_not_reported():
    f = fi("a.py", sym("f"))
    assert find_changed_symbols({"a.py": f}, {"a.py": f}, [fc("a.py")]) == []


def test_fallback_overlap_when_base_unavailable():
    head = {"a.py": fi("a.py", sym("f", start=1, end=3), sym("g", start=10, end=12))}
    for base in ({}, {"a.py": None}):
        res = find_changed_symbols(head, base, [fc("a.py", ranges=[[11, 11]])])
        assert summary(res) == [("a.py", "g", "modified")]
    assert find_changed_symbols(head, {}, [fc("a.py", ranges=[])]) == []


def test_renamed_compares_under_old_path():
    base = {"old.py": fi("old.py", sym("f", path="old.py", h="1"), sym("k", path="old.py"))}
    head = {"new.py": fi("new.py", sym("f", path="new.py", h="2"), sym("k", path="new.py"))}
    res = find_changed_symbols(head, base, [fc("new.py", "renamed", prev="old.py")])
    assert summary(res) == [("new.py", "f", "modified")]


def test_ordering_and_is_public():
    head = {
        "b.py": fi("b.py", sym("z", path="b.py", start=1)),
        "a.py": fi("a.py", sym("y", start=5, end=6, public=False), sym("x", start=1)),
    }
    res = find_changed_symbols(head, {}, [fc("b.py", "added"), fc("a.py", "added")])
    assert [(r.path, r.qualname) for r in res] == [("a.py", "x"), ("a.py", "y"), ("b.py", "z")]
    assert res[1].is_public is False


def test_unsupported_head_file_ignored():
    assert find_changed_symbols({}, {}, [fc("x.txt", "added"), fc("y.txt")]) == []


def test_duplicate_qualnames_compared_by_occurrence():
    base = {"a.py": fi("a.py", sym("p", h="1"), sym("p", h="2", start=5, end=6))}
    head = {"a.py": fi("a.py", sym("p", h="1"), sym("p", h="3", start=5, end=6))}
    res = find_changed_symbols(head, base, [fc("a.py")])
    assert [(r.start_line, r.change) for r in res] == [(5, "modified")]
    head2 = {"a.py": fi("a.py", sym("p", h="1"))}
    res = find_changed_symbols(head2, base, [fc("a.py")])
    assert [(r.start_line, r.change) for r in res] == [(5, "removed")]


def test_end_to_end_extract():
    old = b"def f(a):\n    x = 1\n    y = 2\n    return x + y\n\n\ndef g(a):\n    return a\n"
    new = b"def f(a):\n    x = 1\n    return x\n\n\ndef g(a, b):\n    return a\n"
    base = {"a.py": extract_file("a.py", old)}
    head = {"a.py": extract_file("a.py", new)}
    res = find_changed_symbols(head, base, [fc("a.py")])
    assert summary(res) == [("a.py", "f", "modified"), ("a.py", "g", "signature_changed")]


def test_parse_error_base_uses_fallback():
    base_fi = fi("a.py", sym("f", h="x"))
    base_fi.parse_error = True
    head = {"a.py": fi("a.py", sym("f", start=1, end=3), sym("g", start=10, end=12))}
    res = find_changed_symbols(head, {"a.py": base_fi}, [fc("a.py", ranges=[[11, 11]])])
    assert summary(res) == [("a.py", "g", "modified")]


def test_parse_error_head_uses_fallback_no_spurious_removed():
    head_fi = fi("a.py", sym("f", start=1, end=3))
    head_fi.parse_error = True
    base = {"a.py": fi("a.py", sym("f"), sym("gone", start=10, end=11))}
    assert find_changed_symbols({"a.py": head_fi}, base, [fc("a.py")]) == []
    res = find_changed_symbols({"a.py": head_fi}, base, [fc("a.py", ranges=[[2, 2]])])
    assert summary(res) == [("a.py", "f", "modified")]


def test_removed_file_with_parse_error_base_still_reports():
    base_fi = fi("a.py", sym("f"))
    base_fi.parse_error = True
    res = find_changed_symbols({}, {"a.py": base_fi}, [fc("a.py", "removed")])
    assert summary(res) == [("a.py", "f", "removed")]


def test_fallback_boundaries():
    head = {"a.py": fi("a.py", sym("f", start=5, end=8))}
    cases = {(3, 5): True, (8, 9): True, (3, 4): False, (9, 10): False}
    for (a, b), hit in cases.items():
        res = find_changed_symbols(head, {}, [fc("a.py", ranges=[[a, b]])])
        assert bool(res) is hit, (a, b)


def test_pure_deletion_empty_ranges_modified():
    base = {"a.py": fi("a.py", sym("f", h="1"))}
    head = {"a.py": fi("a.py", sym("f", h="2"))}
    res = find_changed_symbols(head, base, [fc("a.py", ranges=[])])
    assert summary(res) == [("a.py", "f", "modified")]


def test_removed_symbol_in_renamed_file_has_base_path():
    base = {"old.py": fi("old.py", sym("f", path="old.py"), sym("gone", path="old.py", start=9, end=9))}
    head = {"new.py": fi("new.py", sym("f", path="new.py"))}
    res = find_changed_symbols(head, base, [fc("new.py", "renamed", prev="old.py")])
    assert summary(res) == [("old.py", "gone", "removed")]


def test_head_without_index_but_base_exists():
    base = {"a.py": fi("a.py", sym("f"))}
    assert find_changed_symbols({}, base, [fc("a.py")]) == []


def test_other_statuses_do_not_crash():
    f = fi("a.py", sym("f"))
    for st in ("unchanged", "copied", "changed"):
        assert find_changed_symbols({"a.py": f}, {"a.py": f}, [fc("a.py", st)]) == []
