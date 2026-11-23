import pytest

from app.config import Settings
from tests.conftest import _assert_test_database

BASE = "postgresql+psycopg://codeguard:codeguard@127.0.0.1:5433/"


@pytest.mark.parametrize("name", ["codeguard", "prod", "codeguard_test_backup", "test"])
def test_guard_refuses_non_test_database(name):
    with pytest.raises(RuntimeError):
        _assert_test_database(BASE + name)


def test_guard_refuses_when_only_host_contains_test():
    with pytest.raises(RuntimeError):
        _assert_test_database("postgresql+psycopg://u:p@db_test:5433/codeguard")


def test_guard_accepts_test_database():
    _assert_test_database(BASE + "codeguard_test")


def test_plan2_settings_defaults():
    s = Settings(_env_file=None)
    assert s.poll_interval_seconds == 120
    assert s.max_pr_files == 500
    assert s.max_patch_bytes == 200_000
