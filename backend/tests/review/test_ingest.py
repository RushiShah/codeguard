import pytest
import sqlalchemy as sa

from app.config import Settings
from app.ingestion.errors import InvalidArchive, UnsafeArchive
from app.ingestion.github_source import (
    FetchResult,
    GitHubAuthError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnavailable,
)
from app.ingestion.store import LocalSnapshotStore
from app.ingestion.types import RawFile
from app.models import (
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Snapshot,
)
from app.review.github_api import ChangedFile, PullSummary
from app.review.ingest import ingest_revision

HEAD = "a" * 40
TOKEN = "ghp_SECRETTOKEN123"
PATCH = "@@ -1,2 +1,3 @@\n a\n+b\n+c\n d\n"


class FakeApi:
    def __init__(self, files=(), truncated=False, head=HEAD, pull_error=None):
        self.files = list(files)
        self.truncated = truncated
        self.head = head
        self.pull_error = pull_error
        self.calls = []
        self.pull_calls = []

    def get_pull(self, repo, number):
        self.pull_calls.append((repo, number))
        if self.pull_error:
            raise self.pull_error
        return PullSummary(
            number, "t", "a", "open", False, "main", "f", "fork/repo",
            f"https://github.com/{repo}/pull/{number}", self.head, "b" * 40,
        )

    def list_pull_files(self, repo, number, max_files):
        self.calls.append((repo, number, max_files))
        return list(self.files), self.truncated


class Fetcher:
    def __init__(self, files=None, error=None):
        self.files = files if files is not None else []
        self.error = error
        self.calls = []

    def __call__(self, repo, ref, token):
        self.calls.append((repo, ref, token))
        if self.error:
            raise self.error
        return FetchResult(ref, list(self.files), [])


def cf(path, patch=PATCH, status="modified", previous_path=None):
    return ChangedFile(path, previous_path, status, 1, 0, patch)


@pytest.fixture
def store(tmp_path):
    return LocalSnapshotStore(tmp_path / "snaps")


@pytest.fixture
def rev(session):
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
    r = PullRequestRevision(
        organization_id=org.id, pull_request_id=pr.id, head_sha=HEAD, base_sha="b" * 40,
        status="pending",
    )
    session.add(r)
    session.flush()
    return r


def files_of(session, rev):
    return {
        f.path: f
        for f in session.scalars(
            sa.select(PullRequestFile).where(PullRequestFile.revision_id == rev.id)
        )
    }


def count(session, model):
    return session.scalar(sa.select(sa.func.count()).select_from(model))


def store_empty(store):
    return not store.root.exists() or not any(store.root.iterdir())


def run(session, store, rev, api, fetcher, **settings):
    ingest_revision(session, store, rev, api, fetcher, TOKEN, Settings(**settings))


def test_happy_path(session, store, rev):
    api = FakeApi([cf("src/a.py")])
    fetcher = Fetcher([RawFile("src/a.py", b"a\nb\nc\nd\n")])
    run(session, store, rev, api, fetcher)
    assert rev.status == "ready" and rev.error is None
    assert fetcher.calls == [("base/repo", HEAD, TOKEN)]
    assert api.calls == [("base/repo", 7, 500)]
    snap = session.get(Snapshot, rev.snapshot_id)
    assert snap.source_ref == f"pr:7@{HEAD[:12]}"
    f = files_of(session, rev)["src/a.py"]
    assert f.patch == PATCH and f.patch_available is True
    assert [tuple(r) for r in f.changed_ranges] == [(2, 3)]
    assert f.organization_id == rev.organization_id
    assert rev.files_total == 1 and rev.patches_truncated is False


def test_missing_patch_uses_whole_file_range(session, store, rev):
    api = FakeApi([cf("big.txt", patch=None)])
    run(session, store, rev, api, Fetcher([RawFile("big.txt", b"1\n2\n3\n4\n5\n")]))
    f = files_of(session, rev)["big.txt"]
    assert f.patch is None and f.patch_available is False
    assert [tuple(r) for r in f.changed_ranges] == [(1, 5)]
    assert rev.patches_truncated is False


def test_oversize_patch_truncated_and_flagged(session, store, rev):
    big = "@@ -1 +1 @@\n+" + "x" * 100 + "\n"
    api = FakeApi([cf("a.txt", patch=big)])
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"l1\nl2\nl3\n")]), max_patch_bytes=50)
    f = files_of(session, rev)["a.txt"]
    assert f.patch is None and f.patch_available is False
    assert [tuple(r) for r in f.changed_ranges] == [(1, 3)]
    assert rev.patches_truncated is True


def test_max_pr_files_truncation_flags(session, store, rev):
    api = FakeApi([cf("a.txt")], truncated=True)
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]), max_pr_files=1)
    assert api.calls[0][2] == 1
    assert rev.status == "ready" and rev.files_total == 1
    assert rev.patches_truncated is True


def test_github_not_found_marks_failed_cleanly(session, store, rev):
    api = FakeApi([cf("a.txt")])
    err = GitHubNotFound(f"404 for token {TOKEN} body secret")
    run(session, store, rev, api, Fetcher(error=err))
    assert rev.status == "failed"
    assert rev.error == "github: not found"
    assert TOKEN not in rev.error and "secret" not in rev.error
    assert rev.snapshot_id is None
    assert count(session, Snapshot) == 0
    assert count(session, PullRequestFile) == 0
    assert store_empty(store)


@pytest.mark.parametrize(
    "exc,msg",
    [
        (GitHubAuthError("x"), "github: authentication failed"),
        (UnsafeArchive("x"), "archive: unsafe path"),
        (InvalidArchive("x"), "archive: invalid"),
    ],
)
def test_error_categories(session, store, rev, exc, msg):
    run(session, store, rev, FakeApi([cf("a.txt")]), Fetcher(error=exc))
    assert rev.status == "failed" and rev.error == msg


def test_unsafe_archive_failed(session, store, rev):
    run(session, store, rev, FakeApi([cf("a.txt")]), Fetcher(error=UnsafeArchive("../etc")))
    assert rev.status == "failed" and rev.error == "archive: unsafe path"
    assert count(session, PullRequestFile) == 0 and store_empty(store)


def test_renamed_file_stores_previous_path(session, store, rev):
    api = FakeApi([cf("new.py", status="renamed", previous_path="old.py")])
    run(session, store, rev, api, Fetcher([RawFile("new.py", b"a\nb\nc\nd\n")]))
    f = files_of(session, rev)["new.py"]
    assert f.previous_path == "old.py" and f.status == "renamed"


def test_removed_file_has_no_ranges(session, store, rev):
    api = FakeApi([cf("gone.py", patch=None, status="removed")])
    run(session, store, rev, api, Fetcher([RawFile("keep.py", b"x\n")]))
    f = files_of(session, rev)["gone.py"]
    assert f.changed_ranges == [] and f.patch_available is False


def test_binary_file_has_no_ranges(session, store, rev):
    api = FakeApi([cf("img.bin", patch=None, status="added")])
    run(session, store, rev, api, Fetcher([RawFile("img.bin", b"\x00\x01\x02\n\n")]))
    assert files_of(session, rev)["img.bin"].changed_ranges == []


@pytest.mark.parametrize("exc", [GitHubRateLimited("x"), GitHubUnavailable("x")])
def test_transient_errors_propagate_and_leave_pending(session, store, rev, exc):
    with pytest.raises(type(exc)):
        run(session, store, rev, FakeApi([cf("a.txt")]), Fetcher(error=exc))
    session.refresh(rev)
    assert rev.status == "pending" and rev.error is None and rev.snapshot_id is None
    assert count(session, PullRequestFile) == 0 and count(session, Snapshot) == 0
    assert store_empty(store)


def test_ready_revision_rerun_is_noop(session, store, rev):
    api = FakeApi([cf("a.txt")])
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    sid = rev.snapshot_id
    before = sorted(p.name for p in store.root.iterdir())
    fetcher = Fetcher([RawFile("a.txt", b"zzz")])
    run(session, store, rev, api, fetcher)
    assert fetcher.calls == [] and rev.status == "ready" and rev.snapshot_id == sid
    assert count(session, Snapshot) == 1
    assert sorted(p.name for p in store.root.iterdir()) == before


def test_ready_revision_not_wiped_by_failing_rerun(session, store, rev):
    api = FakeApi([cf("a.txt")])
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    sid = rev.snapshot_id
    run(session, store, rev, api, Fetcher(error=GitHubNotFound("x")))
    assert rev.status == "ready" and rev.snapshot_id == sid and rev.error is None
    assert count(session, Snapshot) == 1 and len(files_of(session, rev)) == 1


def test_poison_patches_become_unavailable(session, store, rev):
    api = FakeApi([
        cf("s.txt", patch="@@ -1 +1 @@\n+" + chr(0xD800) + "\n"),
        cf("n.txt", patch="@@ -1 +1 @@\n+a" + chr(0) + "\n"),
    ])
    fx = Fetcher([RawFile("s.txt", b"1\n2\n"), RawFile("n.txt", b"1\n2\n3\n")])
    run(session, store, rev, api, fx)
    fs = files_of(session, rev)
    for name, end in (("s.txt", 2), ("n.txt", 3)):
        assert fs[name].patch is None and fs[name].patch_available is False
        assert [tuple(r) for r in fs[name].changed_ranges] == [(1, end)]
    assert rev.status == "ready" and rev.patches_truncated is True


def test_nul_path_and_long_status_skipped(session, store, rev):
    api = FakeApi([cf("a" + chr(0) + "b"), cf("c.txt", status="x" * 17), cf("ok.txt")])
    run(session, store, rev, api, Fetcher([RawFile("ok.txt", b"a\nb\nc\nd\n")]))
    assert set(files_of(session, rev)) == {"ok.txt"}
    assert rev.status == "ready" and rev.files_total == 1 and rev.patches_truncated is True


def test_snapshot_failure_after_files_listed_is_all_or_nothing(session, store, rev):
    api = FakeApi([cf("a.txt"), cf("b.txt")])
    run(session, store, rev, api, Fetcher(error=GitHubNotFound("boom")))
    assert rev.status == "failed"
    assert count(session, PullRequestFile) == 0
    assert count(session, Snapshot) == 0


def test_rerun_on_failed_revision_succeeds(session, store, rev):
    api = FakeApi([cf("a.txt")])
    run(session, store, rev, api, Fetcher(error=GitHubNotFound("x")))
    assert rev.status == "failed"
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    assert rev.status == "ready" and rev.error is None
    assert len(files_of(session, rev)) == 1 and rev.files_total == 1
    # a second success re-run does not duplicate rows
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    assert len(files_of(session, rev)) == 1


def test_same_head_completes_even_if_latest_head_moved_on(session, store, rev):
    pr = session.get(PullRequest, rev.pull_request_id)
    pr.latest_head_sha = "c" * 40
    session.flush()
    api = FakeApi([cf("a.txt")])
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    assert rev.status == "ready" and rev.snapshot_id is not None
    assert api.pull_calls == [("base/repo", 7)]


def test_head_moved_marks_failed_without_fetching(session, store, rev):
    api = FakeApi([cf("a.txt")], head="c" * 40)
    fetcher = Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")])
    run(session, store, rev, api, fetcher)
    assert rev.status == "failed" and rev.error == "superseded: head moved"
    assert rev.snapshot_id is None
    assert fetcher.calls == []
    assert count(session, PullRequestFile) == 0 and count(session, Snapshot) == 0
    assert store_empty(store)


@pytest.mark.parametrize("exc", [GitHubRateLimited("x"), GitHubUnavailable("x")])
def test_get_pull_transient_errors_propagate_and_leave_pending(session, store, rev, exc):
    fetcher = Fetcher([RawFile("a.txt", b"a\n")])
    with pytest.raises(type(exc)):
        run(session, store, rev, FakeApi([cf("a.txt")], pull_error=exc), fetcher)
    session.refresh(rev)
    assert rev.status == "pending" and rev.error is None and fetcher.calls == []
    assert count(session, PullRequestFile) == 0 and store_empty(store)


@pytest.mark.parametrize(
    "exc,msg",
    [
        (GitHubNotFound("x"), "github: not found"),
        (GitHubAuthError("x"), "github: authentication failed"),
    ],
)
def test_get_pull_permanent_errors_mark_failed(session, store, rev, exc, msg):
    fetcher = Fetcher([RawFile("a.txt", b"a\n")])
    run(session, store, rev, FakeApi([cf("a.txt")], pull_error=exc), fetcher)
    assert rev.status == "failed" and rev.error == msg
    assert fetcher.calls == [] and count(session, PullRequestFile) == 0 and store_empty(store)


def test_overlong_path_skipped_and_flagged(session, store, rev):
    api = FakeApi([cf("x" * 1025), cf("a.txt")])
    run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\nc\nd\n")]))
    assert rev.status == "ready" and set(files_of(session, rev)) == {"a.txt"}
    assert rev.files_total == 1 and rev.patches_truncated is True


def test_non_ingest_exception_propagates_and_leaves_revision_unfailed(session, store, rev):
    with pytest.raises(RuntimeError):
        run(session, store, rev, FakeApi([cf("a.txt")]), Fetcher(error=RuntimeError("db down")))
    session.refresh(rev)
    assert rev.status == "pending" and rev.error is None
    assert count(session, PullRequestFile) == 0


def test_failure_after_snapshot_built_cleans_store(session, store, rev, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("post-build failure")

    monkeypatch.setattr(store, "get", boom)
    api = FakeApi([cf("a.txt", patch=None)])
    with pytest.raises(RuntimeError):
        run(session, store, rev, api, Fetcher([RawFile("a.txt", b"a\nb\n")]))
    session.refresh(rev)
    assert rev.status == "pending" and rev.snapshot_id is None
    assert count(session, Snapshot) == 0
    assert store_empty(store)
