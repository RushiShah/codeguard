from app.config import Settings
from app.review.index.blast import Impact
from app.review.index.changes import ChangedSymbol, FileChange
from app.review.index.risk import assess_risk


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


def fc(path, status="modified"):
    return FileChange(path, None, status, [[1, 5]])


def assess(impacts, paths=("src/svc.py",), parsed=None, st=None):
    changes = [fc(p) for p in paths]
    parsed = set(paths) if parsed is None else parsed
    return assess_risk(impacts, [i.symbol for i in impacts], changes, parsed, st or settings())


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


def test_mixed_parsed_unparsed_not_unknown():
    r = assess([], paths=("src/a.py", "src/b.py"), parsed={"src/a.py"})
    assert r.level == "low"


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
    ]
    for c in cases:
        assert all("safe" not in x.lower() for x in c.reasons)
