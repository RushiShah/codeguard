import json
import logging

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.ingestion.builder import build_snapshot
from app.ingestion.github_source import GitHubAuthError, GitHubNotFound, GitHubRateLimited
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import (
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    RevisionAnalysis,
)
from app.review import analyze as analyze_module
from app.review.analyze import analyze_revision
from app.review.index.changes import ChangedSymbol

HEAD = "a" * 40
BASE = "b" * 40
TOKEN = "ghp_ANALYZE_SECRET_9f3c71"

LIB_BASE = b"def helper(x):\n    return x + 1\n\n\ndef other():\n    return 2\n"
LIB_HEAD = b"def other():\n    return 2\n"
APP = b"from lib import other\n\n\ndef run_app():\n    return helper(1)\n"
BASE_GAP_1 = "base version unavailable for 1 changed code file: deleted code can't be detected"


class FakeApi:
    """Serves base files from a dict; holds a token it must never leak."""

    def __init__(self, files=None, error=None, error_after=0):
        self.token = TOKEN
        self.files = dict(files or {})
        self.error = error
        self.error_after = error_after
        self.calls = []

    def get_file(self, repo, path, ref, max_bytes):
        self.calls.append((repo, path, ref, max_bytes))
        if self.error is not None and len(self.calls) > self.error_after:
            raise self.error
        return self.files.get(path)


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


@pytest.fixture
def ctx(session):
    org = Organization(name="o")
    session.add(org)
    session.flush()
    proj = Project(
        organization_id=org.id, name="p", source_type="github", github_repo="base/repo",
    )
    session.add(proj)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=7, title="t", author="a",
        state="open", draft=False, base_ref="main", head_ref="f", head_repo="fork/repo",
        html_url="https://github.com/base/repo/pull/7", latest_head_sha=HEAD,
    )
    session.add(pr)
    session.flush()
    return proj, pr


def make_rev(session, store, ctx, head_files, changes, status="ready", truncated=False):
    proj, pr = ctx
    snap = build_snapshot(
        session, store, proj, "pr:7", [RawFile(p, d) for p, d in head_files.items()]
    )
    rev = PullRequestRevision(
        organization_id=proj.organization_id, pull_request_id=pr.id, head_sha=HEAD,
        base_sha=BASE, status=status, snapshot_id=snap.id, patches_truncated=truncated,
    )
    session.add(rev)
    session.flush()
    for path, status_, ranges, prev in changes:
        session.add(
            PullRequestFile(
                organization_id=proj.organization_id, revision_id=rev.id, path=path,
                previous_path=prev, status=status_, additions=1, deletions=1,
                patch=None, patch_available=False, changed_ranges=ranges,
            )
        )
    session.flush()
    return rev


def run(session, store, rev, api, **settings):
    analyze_revision(session, store, rev, api, Settings(**settings))


def analyses(session, rev):
    return list(
        session.scalars(
            sa.select(RevisionAnalysis).where(RevisionAnalysis.revision_id == rev.id)
        )
    )


def only(session, rev):
    rows = analyses(session, rev)
    assert len(rows) == 1
    return rows[0]


def dump(a):
    return json.dumps(
        [a.status, a.error, a.risk_level, a.risk_reasons, a.changed_symbols, a.impacts,
         a.stats],
        ensure_ascii=False,
    )


def test_removed_function_still_called_is_high(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    api = FakeApi({"lib.py": LIB_BASE})
    run(session, store, rev, api)
    assert api.calls == [("base/repo", "lib.py", BASE, 1_000_000)]
    a = only(session, rev)
    assert a.status == "ready" and a.error is None
    assert a.organization_id == rev.organization_id
    removed = [c for c in a.changed_symbols if c["change"] == "removed"]
    assert len(removed) == 1 and removed[0]["qualname"] == "helper"
    assert removed[0]["path"] == "lib.py"
    assert a.risk_level == "high"
    assert any("helper" in r for r in a.risk_reasons)
    imp = [i for i in a.impacts if i["symbol"]["qualname"] == "helper"]
    assert len(imp) == 1
    assert {"path": "app.py", "line": 5} == {
        k: imp[0]["callers"][0][k] for k in ("path", "line")
    }
    assert imp[0]["caller_count"] == 1
    assert a.stats["base_files_fetched"] == 1 and a.stats["base_files_skipped"] == 0
    assert a.stats["changed_symbols_total"] == len(a.changed_symbols)
    assert a.stats["impacts_total"] == len(a.impacts)
    assert a.stats["files_indexed"] == 2


def test_removed_file_reports_removed_symbols(session, store, ctx):
    gone = b"def gone_fn():\n    return 1\n"
    caller = b"def use():\n    return gone_fn()\n"
    rev = make_rev(
        session, store, ctx, {"use.py": caller}, [("gone.py", "removed", [], None)]
    )
    api = FakeApi({"gone.py": gone})
    run(session, store, rev, api)
    a = only(session, rev)
    assert [(c["qualname"], c["change"]) for c in a.changed_symbols] == [("gone_fn", "removed")]
    assert a.impacts[0]["callers"][0]["path"] == "use.py"
    assert a.risk_level == "high"


def test_renamed_file_fetches_previous_path(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"new.py": LIB_HEAD, "app.py": APP},
        [("new.py", "renamed", [[1, 2]], "lib.py")],
    )
    api = FakeApi({"lib.py": LIB_BASE})
    run(session, store, rev, api)
    assert [c[1] for c in api.calls] == ["lib.py"]
    a = only(session, rev)
    assert ("helper", "removed") in [(c["qualname"], c["change"]) for c in a.changed_symbols]


def test_base_none_falls_back_to_ranges(session, store, ctx):
    head = b"def one():\n    return 1\n\n\ndef two():\n    return 2\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[5, 6]], None)])
    api = FakeApi({})
    run(session, store, rev, api)
    a = only(session, rev)
    assert [(c["qualname"], c["change"]) for c in a.changed_symbols] == [("two", "modified")]
    # Final review I1a: an unavailable base is now counted and makes a would-be LOW unknown.
    assert a.stats["base_files_fetched"] == 0 and a.stats["base_files_skipped"] == 0
    assert a.stats["base_files_unavailable"] == 1
    assert a.risk_level == "unknown"
    assert BASE_GAP_1 in a.risk_reasons


def test_base_ingest_error_is_base_unavailable(session, store, ctx):
    head = b"def one():\n    return 1\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[1, 2]], None)])
    run(session, store, rev, FakeApi(error=GitHubNotFound("x")))
    a = only(session, rev)
    assert [(c["qualname"], c["change"]) for c in a.changed_symbols] == [("one", "modified")]
    assert a.stats["base_files_fetched"] == 0 and a.stats["base_files_unavailable"] == 1
    assert a.risk_level == "unknown" and BASE_GAP_1 in a.risk_reasons


def test_base_parse_error_counts_as_unavailable(session, store, ctx):
    head = b"def one():\n    return 1\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[1, 2]], None)])
    run(session, store, rev, FakeApi({"m.py": b"def broken(:\n"}))
    a = only(session, rev)
    assert a.stats["base_files_fetched"] == 1 and a.stats["base_files_unavailable"] == 1
    assert a.risk_level == "unknown" and BASE_GAP_1 in a.risk_reasons


def test_complete_low_pr_is_low(session, store, ctx):
    base = b"def one():\n    return 1\n"
    head = b"def one():\n    return 2\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[2, 2]], None)])
    run(session, store, rev, FakeApi({"m.py": base}))
    a = only(session, rev)
    assert a.risk_level == "low"
    assert a.risk_reasons[0] == "no callers found for changed symbols"
    assert a.stats["base_files_unavailable"] == 0 and a.stats["pr_files_truncated"] is False


def test_unanalyzed_changed_file_in_mixed_pr_is_unknown(session, store, ctx):
    good = b"def one():\n    return 1\n"
    rev = make_rev(
        session, store, ctx, {"m.py": good, "x.py": b"def broken(:\n"},
        [("m.py", "modified", [[1, 2]], None), ("x.py", "modified", [[1, 1]], None)],
    )
    run(session, store, rev, FakeApi({"m.py": good, "x.py": b"def fine():\n    pass\n"}))
    a = only(session, rev)
    assert a.risk_level == "unknown"
    assert "1 changed code file was not analyzed (size, limit or parse error)" in a.risk_reasons


def test_truncated_pr_file_list_is_unknown(session, store, ctx):
    base = b"def one():\n    return 1\n"
    head = b"def one():\n    return 2\n"
    rev = make_rev(
        session, store, ctx, {"m.py": head}, [("m.py", "modified", [[2, 2]], None)],
        truncated=True,
    )
    run(session, store, rev, FakeApi({"m.py": base}))
    a = only(session, rev)
    assert a.stats["pr_files_truncated"] is True
    assert a.risk_level == "unknown"
    assert any(r.startswith("PR file list or a patch was truncated") for r in a.risk_reasons)


def test_renamed_code_file_without_callers_is_unknown(session, store, ctx):
    body = b"def one():\n    return 1\n"
    rev = make_rev(
        session, store, ctx, {"new.py": body}, [("new.py", "renamed", [], "old.py")]
    )
    run(session, store, rev, FakeApi({"old.py": body}))
    a = only(session, rev)
    assert a.risk_level == "unknown"
    assert "1 renamed code file: importers of the old path are not checked" in a.risk_reasons


def test_delete_only_pr_without_callers_is_low(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"README.md": b"x\n"}, [("gone.py", "removed", [], None)]
    )
    run(session, store, rev, FakeApi({"gone.py": b"def gone_fn():\n    return 1\n"}))
    a = only(session, rev)
    assert [(c["qualname"], c["change"]) for c in a.changed_symbols] == [("gone_fn", "removed")]
    assert a.risk_level == "low"
    assert a.risk_reasons[0] == "no callers found for changed symbols"


def test_top_level_only_change_does_not_claim_caller_check(session, store, ctx):
    base = b"LIMIT = 1\n\n\ndef one():\n    return LIMIT\n"
    head = b"LIMIT = 2\n\n\ndef one():\n    return LIMIT\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[1, 1]], None)])
    run(session, store, rev, FakeApi({"m.py": base}))
    a = only(session, rev)
    assert a.changed_symbols == []
    assert a.risk_level == "low"
    assert a.risk_reasons == [
        "no changed functions or classes detected "
        "(top-level code, constants and imports are not tracked)"
    ]


def test_changed_file_indexed_first_under_file_limit(session, store, ctx):
    base = b"def one():\n    return 1\n"
    head = b"def one():\n    return 2\n"
    rev = make_rev(
        session, store, ctx, {"a.py": b"x = 1\n", "z.py": head},
        [("z.py", "modified", [[2, 2]], None)],
    )
    run(session, store, rev, FakeApi({"z.py": base}), max_index_files=1)
    a = only(session, rev)
    assert a.stats["files_indexed"] == 1 and a.stats["files_skipped_limit"] == 1
    assert [(c["qualname"], c["change"]) for c in a.changed_symbols] == [("one", "modified")]
    assert a.risk_level == "low"


def test_logs_duration_and_size_without_token(session, store, ctx, caplog):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    with caplog.at_level(logging.INFO, logger="app.review.analyze"):
        run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    [msg] = [r.getMessage() for r in caplog.records if r.name == "app.review.analyze"]
    assert str(rev.id) in msg and "files_indexed=2" in msg
    assert f"bytes_read={len(LIB_HEAD) + len(APP)}" in msg and "duration=" in msg
    assert TOKEN not in caplog.text and "helper" not in caplog.text


def test_base_auth_error_propagates_and_stores_nothing(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    with pytest.raises(GitHubAuthError):
        run(session, store, rev, FakeApi({"lib.py": LIB_BASE}, error=GitHubAuthError("x")))
    assert analyses(session, rev) == []


def test_max_base_files_counts_skipped(session, store, ctx):
    head = {"a.py": b"def fa():\n    return 1\n", "b.py": b"def fb():\n    return 1\n"}
    rev = make_rev(
        session, store, ctx, head,
        [("b.py", "modified", [[1, 2]], None), ("a.py", "modified", [[1, 2]], None)],
    )
    api = FakeApi(dict(head))
    run(session, store, rev, api, max_base_files=1)
    assert [c[1] for c in api.calls] == ["a.py"]
    a = only(session, rev)
    assert a.stats["base_files_fetched"] == 1 and a.stats["base_files_skipped"] == 1
    assert a.stats["base_files_unavailable"] == 0
    assert a.risk_level == "unknown"
    assert "base check skipped for 1 file (limit or rate limit)" in a.risk_reasons


def test_added_and_unsupported_files_not_fetched(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"n.py": b"def n():\n    return 1\n", "README.md": b"x\n"},
        [("n.py", "added", [[1, 2]], None), ("README.md", "modified", [[1, 1]], None)],
    )
    api = FakeApi({})
    run(session, store, rev, api)
    assert api.calls == []
    a = only(session, rev)
    assert a.stats["base_files_fetched"] == 0 and a.stats["base_files_skipped"] == 0


def test_rate_limited_base_fetch_still_analyzes(session, store, ctx):
    head = {"a.py": b"def fa():\n    return 1\n", "b.py": b"def fb():\n    return 1\n"}
    rev = make_rev(
        session, store, ctx, head,
        [("a.py", "modified", [[1, 2]], None), ("b.py", "modified", [[1, 2]], None)],
    )
    api = FakeApi(dict(head), error=GitHubRateLimited("slow down"))
    run(session, store, rev, api)
    assert len(api.calls) == 1
    a = only(session, rev)
    assert a.status == "ready"
    assert a.stats["base_files_fetched"] == 0 and a.stats["base_files_skipped"] == 2
    assert {c["qualname"] for c in a.changed_symbols} == {"fa", "fb"}
    assert a.risk_level == "unknown"
    assert "base check skipped for 2 files (limit or rate limit)" in a.risk_reasons


def test_rate_limited_after_first_fetch(session, store, ctx):
    head = {"a.py": b"def fa():\n    return 1\n", "b.py": b"def fb():\n    return 1\n"}
    rev = make_rev(
        session, store, ctx, head,
        [("a.py", "modified", [[1, 2]], None), ("b.py", "modified", [[1, 2]], None)],
    )
    api = FakeApi(dict(head), error=GitHubRateLimited("slow"), error_after=1)
    run(session, store, rev, api)
    a = only(session, rev)
    assert a.stats["base_files_fetched"] == 1 and a.stats["base_files_skipped"] == 1


def test_rerun_replaces_single_row(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    first = only(session, rev).id
    run(session, store, rev, FakeApi({}))
    a = only(session, rev)
    assert a.id != first
    assert a.stats["base_files_fetched"] == 0


@pytest.mark.parametrize("status", ["pending", "ingesting", "failed"])
def test_non_ready_revision_is_noop(session, store, ctx, status):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD}, [("lib.py", "modified", [[1, 2]], None)],
        status=status,
    )
    api = FakeApi({"lib.py": LIB_BASE})
    run(session, store, rev, api)
    assert analyses(session, rev) == [] and api.calls == []


def test_missing_snapshot_is_noop(session, store, ctx):
    rev = make_rev(session, store, ctx, {"lib.py": LIB_HEAD}, [])
    rev.snapshot_id = None
    session.flush()
    api = FakeApi({})
    run(session, store, rev, api)
    assert analyses(session, rev) == []


def test_docs_only_is_low(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"README.md": b"# hi\n", "app.py": APP},
        [("README.md", "modified", [[1, 1]], None)],
    )
    run(session, store, rev, FakeApi({}))
    a = only(session, rev)
    assert a.risk_level == "low" and a.risk_reasons == ["no code files changed"]
    assert a.changed_symbols == [] and a.impacts == []


def test_unparsed_code_is_unknown(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"x.py": b"def broken(:\n"},
        [("x.py", "modified", [[1, 1]], None)],
    )
    run(session, store, rev, FakeApi({}))
    assert only(session, rev).risk_level == "unknown"


def test_stored_text_has_no_nul_or_surrogates(session, store, ctx, monkeypatch):
    bad = "hel" + chr(0) + "per" + chr(0xD800)
    sym = ChangedSymbol(bad, bad, "function", "lib.py", "removed", True, 1, 2)
    monkeypatch.setattr(analyze_module, "find_changed_symbols", lambda *a: [sym])
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    session.expire_all()
    a = only(session, rev)
    text = dump(a)
    assert chr(0) not in text
    assert not any(0xD800 <= ord(c) <= 0xDFFF for c in text)
    assert a.changed_symbols[0]["qualname"] == "helper"
    assert a.impacts[0]["symbol"]["name"] == "helper"


def test_no_token_in_stored_json(session, store, ctx):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    a = only(session, rev)
    text = dump(a)
    assert TOKEN not in text and "ghp_" not in text


def test_truncation_caps_and_counts(session, store, ctx, monkeypatch):
    monkeypatch.setattr(analyze_module, "MAX_STORED_SYMBOLS", 1)
    monkeypatch.setattr(analyze_module, "MAX_STORED_IMPACTS", 1)
    head = b"def one():\n    return 1\n\n\ndef two():\n    return 2\n"
    rev = make_rev(session, store, ctx, {"m.py": head}, [("m.py", "modified", [[1, 6]], None)])
    run(session, store, rev, FakeApi({}))
    a = only(session, rev)
    assert len(a.changed_symbols) == 1 and len(a.impacts) == 1
    assert a.stats["changed_symbols_total"] == 2 and a.stats["changed_symbols_truncated"] == 1
    assert a.stats["impacts_total"] == 2 and a.stats["impacts_truncated"] == 1


def test_no_truncation_keys_when_not_cut(session, store, ctx):
    rev = make_rev(session, store, ctx, {"README.md": b"x\n"}, [])
    run(session, store, rev, FakeApi({}))
    stats = only(session, rev).stats
    assert "changed_symbols_truncated" not in stats and "impacts_truncated" not in stats


def test_failure_leaves_previous_row_intact(session, store, ctx, monkeypatch):
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD, "app.py": APP},
        [("lib.py", "modified", [[1, 2]], None)],
    )
    run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    first = only(session, rev).id

    def boom(*a, **k):
        raise RuntimeError("analysis broke")

    # _clean runs after the old row was deleted inside the savepoint.
    monkeypatch.setattr(analyze_module, "_clean", boom)
    with pytest.raises(RuntimeError):
        run(session, store, rev, FakeApi({"lib.py": LIB_BASE}))
    assert only(session, rev).id == first


def test_failure_on_first_run_leaves_no_row(session, store, ctx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("analysis broke")

    monkeypatch.setattr(analyze_module, "blast_radius", boom)
    rev = make_rev(
        session, store, ctx, {"lib.py": LIB_HEAD}, [("lib.py", "modified", [[1, 2]], None)]
    )
    with pytest.raises(RuntimeError):
        run(session, store, rev, FakeApi({}))
    assert analyses(session, rev) == []
