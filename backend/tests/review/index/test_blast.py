from app.config import Settings
from app.review.index.blast import COMMON_NAMES, blast_radius
from app.review.index.build import CodeIndex, build_index
from app.review.index.changes import ChangedSymbol


def make(files: dict[str, str]) -> CodeIndex:
    data = {p: s.encode() for p, s in files.items()}
    return build_index(
        lambda p: data[p],
        [(p, len(d), False) for p, d in data.items()],
        Settings(_env_file=None),
    )


def cs(index, path, qualname, change="modified"):
    s = next(x for x in index.files[path].symbols if x.qualname == qualname)
    return ChangedSymbol(
        s.qualname, s.name, s.kind, path, change, s.is_public, s.start_line, s.end_line
    )


SRC = {
    "app/core.py": "def target():\n    return 1\n",
    "app/mid.py": "from app.core import target\n\n\ndef middle():\n    return target()\n",
    "app/top.py": "from app.mid import middle\n\n\ndef top():\n    return middle()\n",
    "tests/test_top.py": "from app.top import top\n\n\ndef test_top():\n    top()\n",
}


def test_depth_one_and_two_callers():
    idx = make(SRC)
    [imp] = blast_radius(idx, [cs(idx, "app/core.py", "target")])
    got = [(c.path, c.caller, c.depth) for c in imp.callers]
    assert got == [("app/mid.py", "middle", 1), ("app/top.py", "top", 2)]
    assert imp.caller_count == 2
    assert imp.tested is False  # test only reaches depth-2 caller
    assert not imp.ambiguous


def test_tested_via_depth_one_caller():
    idx = make(
        {
            "a.py": "def target():\n    pass\n",
            "b.py": "def user():\n    target()\n",
            "tests/test_b.py": "def test_u():\n    user()\n",
        }
    )
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert imp.tested and imp.caller_count == 1
    assert all(not c.is_test for c in imp.callers)


def test_direct_test_reference_marks_tested_not_counted():
    idx = make(
        {"a.py": "def target():\n    pass\n", "tests/test_a.py": "def test_t():\n    target()\n"}
    )
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert imp.tested and imp.caller_count == 0 and imp.callers == []


def test_not_tested():
    idx = make({"a.py": "def target():\n    pass\n", "b.py": "def u():\n    target()\n"})
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert not imp.tested


def test_self_recursion_excluded():
    idx = make({"a.py": "def target(n):\n    return target(n - 1)\n"})
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert imp.callers == [] and imp.caller_count == 0


def test_mutual_recursion_terminates():
    idx = make(
        {
            "a.py": "def ping():\n    pong()\n\n\ndef pong():\n    ping()\n",
            "b.py": "def entry():\n    ping()\n",
        }
    )
    [imp] = blast_radius(idx, [cs(idx, "a.py", "ping")])
    pairs = {(c.path, c.caller) for c in imp.callers}
    assert pairs == {("b.py", "entry"), ("a.py", "pong")}
    assert imp.caller_count == 2


def test_cap_at_50_with_true_count():
    files = {"a.py": "def target():\n    pass\n"}
    for i in range(60):
        files[f"c{i:02d}.py"] = f"def f{i}():\n    target()\n"
    idx = make(files)
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert imp.caller_count == 60 and len(imp.callers) == 50
    keys = [(c.path, c.line) for c in imp.callers]
    assert keys == sorted(keys)


def test_common_name_ambiguous():
    assert "get" in COMMON_NAMES
    idx = make({"a.py": "def get():\n    pass\n"})
    [imp] = blast_radius(idx, [cs(idx, "a.py", "get")])
    assert imp.ambiguous


def test_duplicate_definition_ambiguous():
    idx = make({"a.py": "def target():\n    pass\n", "b.py": "def target():\n    pass\n"})
    [imp] = blast_radius(idx, [cs(idx, "a.py", "target")])
    assert imp.ambiguous


def test_added_skipped_and_order_follows_input():
    idx = make(
        {
            "a.py": "def one():\n    pass\n\n\ndef two():\n    pass\n\n\ndef new_one():\n    pass\n"
        }
    )
    changed = [
        cs(idx, "a.py", "two"),
        cs(idx, "a.py", "new_one", "added"),
        cs(idx, "a.py", "one"),
    ]
    out = blast_radius(idx, changed)
    assert [i.symbol.qualname for i in out] == ["two", "one"]


def test_removed_uses_base_lines_and_is_ambiguous_if_name_exists_in_head():
    idx = make(
        {
            "a.py": "def other():\n    target()\n\n\ndef target():\n    pass\n",
            "b.py": "def u():\n    target()\n",
        }
    )
    removed = ChangedSymbol("target", "target", "function", "a.py", "removed", True, 1, 10)
    [imp] = blast_radius(idx, [removed])
    assert {(c.path, c.caller) for c in imp.callers} == {("a.py", "other"), ("b.py", "u")}
    assert imp.ambiguous
    gone = ChangedSymbol("vanished", "vanished", "function", "a.py", "removed", True, 1, 2)
    [imp2] = blast_radius(idx, [gone])
    assert not imp2.ambiguous
