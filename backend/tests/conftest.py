import os

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://codeguard:codeguard@127.0.0.1:5433/codeguard_test",
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
# The TestClient sends Host: testserver; production defaults deliberately exclude it.
os.environ["ALLOWED_HOSTS"] = '["127.0.0.1", "localhost", "testserver"]'

from app.config import get_settings  # noqa: E402
from app.db import Base, get_session  # noqa: E402
from app.main import app  # noqa: E402


def _assert_test_database(url: str) -> None:
    """Refuse to run the destructive schema reset against a non-test database."""
    name = sa.engine.make_url(url).database or ""
    if not name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to reset database {name!r}: the test database name must end with '_test'."
        )


def _ensure_database(url: str) -> None:
    u = sa.engine.make_url(url)
    admin = sa.create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        exists = c.execute(
            sa.text("select 1 from pg_database where datname=:n"), {"n": u.database}
        ).scalar()
        if not exists:
            c.execute(sa.text(f'create database "{u.database}"'))
    admin.dispose()


@pytest.fixture(scope="session")
def engine():
    get_settings.cache_clear()
    _assert_test_database(TEST_DATABASE_URL)
    _ensure_database(TEST_DATABASE_URL)
    eng = sa.create_engine(TEST_DATABASE_URL)
    # Never trust a persistent test DB's schema: rebuild it from the models each session.
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def _no_real_tool_containers(monkeypatch):
    """No test starts a real Docker container through the worker's run_tools job: the real
    runner runs with a container stub that reports Docker as unavailable. Tests that need
    other tool results monkeypatch ``app.worker.run_tools`` themselves."""
    from app import worker
    from app.review.tools.runner import run_tools
    from app.review.tools.types import ContainerResult

    def unavailable(spec, settings):
        return ContainerResult("unavailable", None, b"", 0)

    def guarded(session, store, revision, settings):
        run_tools(session, store, revision, settings, run=unavailable)

    monkeypatch.setattr(worker, "run_tools", guarded)


@pytest.fixture(autouse=True)
def _no_review_in_worker(monkeypatch):
    """The worker's review_revision job reaches no provider and stores nothing: it is a
    deterministic stub that reports the review done (queue-draining tests then see every
    job finish). Tests that need the real review monkeypatch ``app.worker.review_revision``
    themselves, for example with the real function and a fake ``provider_factory``."""
    from app import worker
    from app.review.reviewer import ReviewOutcome

    def stub(session, store, revision, settings, **kw):
        return ReviewOutcome("done")

    monkeypatch.setattr(worker, "review_revision", stub)


@pytest.fixture(autouse=True)
def _no_post_in_worker(monkeypatch):
    """The worker's post_review job posts nothing and makes no GitHub call: it is a
    deterministic stub that reports an unchanged summary (queue-draining tests then see the
    job finish). Tests that need the real posting monkeypatch ``app.worker.post_review``
    themselves, with the real function and a fake API."""
    from app import worker
    from app.review.post.poster import PostResult

    def stub(session, revision, api, settings, *, approved_hash, inline_ids):
        return PostResult("unchanged", 0, 0, 0)

    monkeypatch.setattr(worker, "post_review", stub)


@pytest.fixture(autouse=True)
def _no_real_llm_provider(monkeypatch):
    """No test reaches a real LLM: the provider factory raises unless a test overrides it
    (``monkeypatch.setattr(app.review.ai.provider, "get_provider", ...)``). Production code
    looks the factory up at call time, so patching the module attribute covers it: the
    review job and the standards suggestion job (``app.standards.suggest``) alike."""
    from app.review.ai import provider

    def refuse(settings):
        raise AssertionError("real provider requested in a test")

    monkeypatch.setattr(provider, "get_provider", refuse)


# Every GitHubApi method that can change something on GitHub. ``_send`` is the one helper
# all writes go through, so guarding it too also covers any write added later.
GITHUB_WRITE_METHODS = (
    "create_issue_comment",
    "update_issue_comment",
    "create_pull_review",
    "create_pull_comment",
    "_send",
)


@pytest.fixture(autouse=True)
def _no_real_github_writes(monkeypatch):
    """No test writes to GitHub by accident: every write method of ``GitHubApi`` (listed in
    ``GITHUB_WRITE_METHODS``) raises ``AssertionError`` on the class itself, whatever
    transport or token the instance has. Reads are not guarded (their tests use fake
    transports).

    To test the real write methods against a fake transport, a test opts out explicitly by
    requesting the ``real_github_writes`` fixture (or ``pytest.mark.usefixtures`` on a
    module). The opt-out lasts for that one test only: monkeypatch undoes it afterwards.

    Below ``_send``, the shared ``_request`` is wrapped too: any HTTP method other than GET
    raises the same ``AssertionError``, so a future write that skips ``_send`` is caught."""
    from app.review.github_api import GitHubApi

    def refuse(*args, **kwargs):
        raise AssertionError("real GitHub write attempted in a test")

    for name in GITHUB_WRITE_METHODS:
        monkeypatch.setattr(GitHubApi, name, refuse)

    real_request = _ORIGINAL_GITHUB_REQUEST

    def get_only(self, method, *args, **kwargs):
        if method != "GET":
            refuse()
        return real_request(self, method, *args, **kwargs)

    monkeypatch.setattr(GitHubApi, "_request", get_only)


@pytest.fixture
def real_github_writes(_no_real_github_writes, monkeypatch):
    """Lift the write guard for one test: put back the original methods (as they were
    defined on the class at import time). Use only with a fake transport."""
    from app.review.github_api import GitHubApi

    for name in GITHUB_WRITE_METHODS:
        monkeypatch.setattr(GitHubApi, name, _ORIGINAL_GITHUB_WRITES[name])
    monkeypatch.setattr(GitHubApi, "_request", _ORIGINAL_GITHUB_REQUEST)


def _capture_github_writes() -> tuple[dict, object]:
    from app.review.github_api import GitHubApi

    return {name: vars(GitHubApi)[name] for name in GITHUB_WRITE_METHODS}, vars(GitHubApi)["_request"]


# Captured at conftest import, before any fixture patches the class.
_ORIGINAL_GITHUB_WRITES, _ORIGINAL_GITHUB_REQUEST = _capture_github_writes()


@pytest.fixture
def session(engine):
    conn = engine.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    yield s
    s.close()
    trans.rollback()
    conn.close()


@pytest.fixture
def client(session):
    def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
