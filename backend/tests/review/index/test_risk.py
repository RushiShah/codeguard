from app.config import Settings
from app.review.index.blast import Impact
from app.review.index.changes import ChangedSymbol, FileChange
from app.review.index.risk import BEST_EFFORT, Gaps, assess_risk


def settings(**kw):
    kw.setdefault("risk_high_callers", 10)
    kw.setdefault("risk_medium_callers", 3)
    return Settings(**kw)


def sym(qualname="Svc.run", change="modified", public=True, path="src/svc.py"):
    return ChangedSymbol(
        qualname, qualname.rsplit(".", 1)[-1], "function", path, change, public, 1, 5
    )


def impact(s, callers=0, tested=False, ambiguous=False):
    return Impact(s, [], callers, tested, ambiguous)


def fc(path, status="modified", previous=None):
    return FileChange(path, previous, status, [[1, 5]])


def assess(impacts, paths=("src/svc.py",), parsed=None, st=None, changed=None, gaps=None,
           changes=None):
    changes = [fc(p) for p in paths] if changes is None else changes
    parsed = {c.path for c in changes} if parsed is None else parsed
    changed = [i.symbol for i in impacts] if changed is None else changed
    return assess_risk(impacts, changed, changes, parsed, st or settings(), gaps=gaps)


def test_removed_public_with_caller_is_high():
    r = assess([impact(sym(change="removed"), callers=1)])
    assert r.level == "high"
    assert any("Svc.run" in x and "src/svc.py" in x and "1" in x for x in r.reasons)
    assert "call graph is name-matched and best-effort" in r.reasons


def test_ambiguous_removed_with_many_callers_is_medium_not_high():
    r = assess([impact(sym("get", "removed"), callers=20, ambiguous=True)])
    assert r.level == "medium"


def test_three_untested_callers_medium_tested_low():
    s = sym(public=False)
    assert assess([impact(s, callers=3, tested=False)]).level == "medium"
    assert assess([impact(s, callers=3, tested=True)]).level == "low"


def test_ten_callers_is_high():
    assert assess([impact(sym(), callers=10, tested=True)]).level == "high"


def test_migration_path_is_medium():
    for p in ("db/migrations/001.py", "migrations/x.py", "alembic/versions/a.py", "schema.sql"):
        r = assess([], paths=(p, "src/svc.py"))
        assert r.level == "medium", p


def test_docs_only_is_low():
    r = assess([], paths=("README.md",), parsed=set())
    assert r.level == "low"
    assert "no code files changed" in r.reasons


def test_unparsed_code_is_unknown():
    r = assess([], paths=("src/a.py",), parsed=set())
    assert r.level == "unknown"
    assert r.reasons == ["code file could not be analyzed (src/a.py)"]


def test_mixed_parsed_unparsed_is_unknown_with_reason():
    # Was LOW before the final review (I1c): an unanalyzed changed code file is a gap.
    r = assess([], paths=("src/a.py", "src/b.py"), parsed={"src/a.py"})
    assert r.level == "unknown"
    assert "1 changed code file was not analyzed (size, limit or parse error)" in r.reasons


def test_complete_low_pr_stays_low():
    r = assess([impact(sym(), callers=0)])
    assert r.level == "low"
    assert r.reasons == ["no callers found for changed symbols", BEST_EFFORT]


def test_base_unavailable_makes_low_unknown():
    r = assess([impact(sym(), callers=0)], gaps=Gaps(base_unavailable=2))
    assert r.level == "unknown"
    assert (
        "base version unavailable for 2 changed code files: deleted code can't be detected"
        in r.reasons
    )
    assert r.reasons[0] == "no callers found for changed symbols"


def test_base_skipped_makes_low_unknown():
    r = assess([impact(sym(), callers=0)], gaps=Gaps(base_skipped=1))
    assert r.level == "unknown"
    assert "base check skipped for 1 file (limit or rate limit)" in r.reasons


def test_truncated_pr_makes_low_unknown():
    r = assess([impact(sym(), callers=0)], gaps=Gaps(pr_files_truncated=True))
    assert r.level == "unknown"
    assert any(x.startswith("PR file list or a patch was truncated") for x in r.reasons)


def test_truncated_docs_only_is_unknown_and_does_not_claim_no_code():
    r = assess([], paths=("README.md",), parsed=set(), gaps=Gaps(pr_files_truncated=True))
    assert r.level == "unknown"
    assert "no code files changed" not in r.reasons


def test_renamed_code_file_makes_low_unknown():
    changes = [fc("src/new.py", "renamed", "src/old.py")]
    r = assess([impact(sym(path="src/new.py"), callers=0)], changes=changes)
    assert r.level == "unknown"
    assert "1 renamed code file: importers of the old path are not checked" in r.reasons


def test_gap_reasons_counted_per_kind_and_plural():
    changes = [fc("a.py", "renamed", "x.py"), fc("b.py", "renamed", "y.py"), fc("c.py")]
    r = assess(
        [], changes=changes, parsed={"a.py", "b.py"},
        gaps=Gaps(base_unavailable=1, base_skipped=3),
    )
    assert r.level == "unknown"
    assert "base version unavailable for 1 changed code file: deleted code can't be detected" in r.reasons
    assert "base check skipped for 3 files (limit or rate limit)" in r.reasons
    assert "1 changed code file was not analyzed (size, limit or parse error)" in r.reasons
    assert "2 renamed code files: importers of the old path are not checked" in r.reasons


def test_high_and_medium_not_downgraded_but_list_gaps():
    gaps = Gaps(base_unavailable=1)
    high = assess([impact(sym(change="removed"), callers=1)], gaps=gaps)
    assert high.level == "high"
    assert any(x.startswith("base version unavailable") for x in high.reasons)
    med = assess([impact(sym(public=False), callers=3)], gaps=gaps)
    assert med.level == "medium"
    assert any(x.startswith("base version unavailable") for x in med.reasons)
    assert med.reasons[-1] == BEST_EFFORT


def test_gap_reasons_survive_reason_cap():
    imps = [impact(sym(f"f{i}", "removed"), callers=1) for i in range(30)]
    r = assess(imps, gaps=Gaps(pr_files_truncated=True))
    assert any(x.startswith("PR file list or a patch was truncated") for x in r.reasons)


def test_no_changed_symbols_reason_does_not_claim_caller_check():
    r = assess([], changed=[])
    assert r.level == "low"
    assert r.reasons == [
        "no changed functions or classes detected "
        "(top-level code, constants and imports are not tracked)"
    ]


def test_only_added_symbols_reason():
    r = assess([], changed=[sym(change="added")])
    assert r.level == "low"
    assert "no callers found for changed symbols" not in r.reasons
    assert r.reasons[0].startswith("only new functions or classes detected")


def test_callers_below_threshold_grammar():
    one = assess([impact(sym(public=False), callers=1, tested=True)])
    assert one.reasons[0] == "1 changed symbol has callers, below risk thresholds"
    two = assess([
        impact(sym("a", public=False), callers=1, tested=True),
        impact(sym("b", public=False), callers=2, tested=True),
    ])
    assert two.reasons[0] == "2 changed symbols have callers, all below risk thresholds"


def test_thresholds_from_settings():
    imp = [impact(sym(public=False), callers=2, tested=True)]
    assert assess(imp, st=settings(risk_high_callers=2)).level == "high"
    assert assess(imp).level == "low"
    imp = [impact(sym(public=False), callers=2)]
    assert assess(imp, st=settings(risk_medium_callers=2)).level == "medium"


def test_reasons_cap_and_never_safe():
    imps = [impact(sym(f"f{i}", "removed"), callers=1) for i in range(30)]
    r = assess(imps)
    assert len(r.reasons) <= 21 + 1
    assert any(x.startswith("... and") for x in r.reasons)
    cases = [
        r,
        assess([]),
        assess([], paths=("README.md",), parsed=set()),
        assess([], paths=("a.py",), parsed=set()),
        assess([impact(sym(), callers=0)]),
        assess([], changed=[]),
        assess(
            [], changes=[fc("a.py", "renamed", "b.py"), fc("c.py")], parsed={"a.py"},
            gaps=Gaps(base_unavailable=1, base_skipped=1, pr_files_truncated=True),
        ),
    ]
    for c in cases:
        assert all("safe" not in x.lower() for x in c.reasons)
