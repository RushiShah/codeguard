"""Task 4 (Plan 3B): standards service (effective rules, pack adoption, writes)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.models import Organization, Project, Snapshot, StandardRule
from app.org import get_or_create_default_org
from app.standards import service
from app.standards.packs import PACKS
from app.standards.service import adopt_pack, effective_rules

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
BODY = "languages: [python]\npattern: eval(...)\n"


def mk_project(session, org=None, name="p"):
    org = org or get_or_create_default_org(session)
    p = Project(organization_id=org.id, name=name, source_type="github", github_repo="a/b")
    session.add(p)
    session.flush()
    return p


def mk_rule(session, org_id, project=None, **kw):
    f = dict(
        key="r1", title="T", kind="guidance", ecosystem="python", severity="medium",
        origin="custom", guidance="Do the thing.", status="active", enabled=True,
        updated_at=NOW,
    )
    f.update(kw)
    r = StandardRule(
        organization_id=org_id, project_id=project.id if project is not None else None, **f
    )
    session.add(r)
    session.flush()
    return r


def mk_snapshot(session, project, ecosystems, status="ready", age=0):
    s = Snapshot(
        organization_id=project.organization_id, project_id=project.id, source_ref="x",
        status=status, stack={"ecosystems": ecosystems, "frameworks": []},
        created_at=NOW - timedelta(minutes=age),
    )
    session.add(s)
    session.flush()
    return s


def keys(rules):
    return [r.key for r in rules]


def test_org_only(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="b-rule")
    mk_rule(session, org.id, key="a-rule")
    assert keys(effective_rules(session, p)) == ["a-rule", "b-rule"]


def test_project_override_replaces(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="k1", severity="low")
    mk_rule(session, org.id, p, key="k1", severity="high")
    (r,) = effective_rules(session, p)
    assert r.project_id == p.id and r.severity == "high"


def test_project_disabled_removes_org_rule(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="k1")
    mk_rule(session, org.id, p, key="k1", enabled=False)
    assert effective_rules(session, p) == []


def test_disabled_org_rule_absent_and_not_active_absent(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="off", enabled=False)
    mk_rule(session, org.id, key="sug", status="suggested", origin="suggested")
    mk_rule(session, org.id, key="rej", status="rejected", enabled=False)
    mk_rule(session, org.id, key="ok")
    assert keys(effective_rules(session, p)) == ["ok"]


def test_project_override_enables_disabled_org_rule(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="k1", enabled=False)
    mk_rule(session, org.id, p, key="k1", enabled=True)
    assert keys(effective_rules(session, p)) == ["k1"]


def test_other_project_and_org_rows_ignored(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    q = mk_project(session, name="q")
    other = Organization(name="Other")
    session.add(other)
    session.flush()
    mk_rule(session, org.id, q, key="q-only")
    mk_rule(session, other.id, key="foreign")
    assert effective_rules(session, p) == []


def test_ecosystem_filter_applies_to_both_kinds(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_snapshot(session, p, ["python"])
    mk_rule(session, org.id, key="py-g", ecosystem="python")
    mk_rule(session, org.id, key="php-g", ecosystem="php")
    mk_rule(
        session, org.id, key="py-x", kind="executable", guidance=None, semgrep_yaml=BODY
    )
    mk_rule(
        session, org.id, key="php-x", kind="executable", ecosystem="php", guidance=None,
        semgrep_yaml=BODY,
    )
    assert keys(effective_rules(session, p)) == ["py-g", "py-x"]


def test_no_snapshot_or_empty_ecosystems_returns_all(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="py", ecosystem="python")
    mk_rule(session, org.id, key="php", ecosystem="php")
    assert keys(effective_rules(session, p)) == ["php", "py"]
    mk_snapshot(session, p, [])
    assert keys(effective_rules(session, p)) == ["php", "py"]


def test_latest_ready_snapshot_decides(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_snapshot(session, p, ["php"], age=10)
    mk_snapshot(session, p, ["python"], age=1)
    mk_snapshot(session, p, ["dart"], status="failed", age=0)
    mk_rule(session, org.id, key="py", ecosystem="python")
    mk_rule(session, org.id, key="php", ecosystem="php")
    assert keys(effective_rules(session, p)) == ["py"]


def test_ordering_by_ecosystem_then_key(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="z", ecosystem="dart")
    mk_rule(session, org.id, key="b", ecosystem="python")
    mk_rule(session, org.id, key="a", ecosystem="python")
    assert keys(effective_rules(session, p)) == ["z", "a", "b"]


def test_kinds_filter(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="g")
    mk_rule(session, org.id, key="x", kind="executable", guidance=None, semgrep_yaml=BODY)
    assert keys(effective_rules(session, p, kinds=["executable"])) == ["x"]
    assert keys(effective_rules(session, p, kinds={"guidance"})) == ["g"]


def test_deleting_org_rule_keeps_project_only_rule(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    o = mk_rule(session, org.id, key="k1")
    mk_rule(session, org.id, p, key="k1", title="Proj")
    session.delete(o)
    session.flush()
    (r,) = effective_rules(session, p)
    assert r.title == "Proj"


def test_effective_uses_at_most_two_queries(session):
    from sqlalchemy import event

    org = get_or_create_default_org(session)
    p = mk_project(session)
    for i in range(10):
        mk_rule(session, org.id, key=f"rule-{i}")
    n = []
    conn = session.connection()
    event.listen(conn, "before_cursor_execute", lambda *a: n.append(1))
    effective_rules(session, p)
    assert len(n) <= 2  # org+project rows in one query, latest import snapshot
    snap = mk_snapshot(session, p, ["python"])
    n.clear()
    effective_rules(session, p, snapshot_id=snap.id)
    assert len(n) <= 2  # org+project rows, the given snapshot


def _pr_snapshot(session, project, number, ecosystems, age):
    from app.models import PullRequest, PullRequestRevision

    snap = mk_snapshot(session, project, ecosystems, age=age)
    pr = PullRequest(
        organization_id=project.organization_id, project_id=project.id, number=number,
        title="t", author="a", state="open", draft=False, base_ref="main", head_ref="f",
        head_repo="a/b", html_url=f"https://github.com/a/b/pull/{number}",
        latest_head_sha="a" * 40,
    )
    session.add(pr)
    session.flush()
    session.add(PullRequestRevision(
        organization_id=project.organization_id, pull_request_id=pr.id, head_sha="a" * 40,
        base_sha="b" * 40, status="ready", snapshot_id=snap.id,
    ))
    session.flush()
    return snap


def test_ecosystem_filter_uses_the_given_pr_snapshot(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="py", ecosystem="python")
    mk_rule(session, org.id, key="php", ecosystem="php")
    mk_rule(session, org.id, key="dart", ecosystem="dart")
    snap_a = _pr_snapshot(session, p, 1, ["python"], age=10)
    snap_b = _pr_snapshot(session, p, 2, ["php"], age=1)  # newer, PR B
    # PR A's review keeps its own head's ecosystems despite PR B's newer snapshot.
    assert keys(effective_rules(session, p, snapshot_id=snap_a.id)) == ["py"]
    assert keys(effective_rules(session, p, snapshot_id=snap_b.id)) == ["php"]
    # Without a snapshot: PR heads never decide; no import snapshot yet means no filter.
    assert keys(effective_rules(session, p)) == ["dart", "php", "py"]
    mk_snapshot(session, p, ["dart"], age=30)  # an older default-branch import
    assert keys(effective_rules(session, p)) == ["dart"]
    assert keys(effective_rules(session, p, snapshot_id=snap_a.id)) == ["py"]


def test_ecosystem_filter_ignores_another_projects_snapshot_id(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    other = mk_project(session, name="q")
    foreign = mk_snapshot(session, other, ["php"])
    mk_rule(session, org.id, key="py", ecosystem="python")
    assert keys(effective_rules(session, p, snapshot_id=foreign.id)) == ["py"]


# ---------------------------------------------------------------- adopt_pack


def test_adopt_creates_all_then_skips_all(session):
    org = get_or_create_default_org(session)
    pack = PACKS["python-core"]
    res = adopt_pack(session, org.id, "python-core", now=NOW)
    assert (res.created, res.skipped) == (len(pack.rules), 0)
    rows = session.query(StandardRule).filter_by(organization_id=org.id).all()
    assert len(rows) == len(pack.rules)
    assert all(
        r.origin == "starter" and r.pack == "python-core" and r.status == "active"
        and r.enabled and r.project_id is None and r.ecosystem == "python"
        and r.updated_at == NOW
        for r in rows
    )
    again = adopt_pack(session, org.id, "python-core", now=NOW)
    assert (again.created, again.skipped) == (0, len(pack.rules))


def test_adopt_executable_rows_have_guidance_and_body(session):
    org = get_or_create_default_org(session)
    adopt_pack(session, org.id, "python-core", now=NOW)
    for pr in PACKS["python-core"].rules:
        row = session.query(StandardRule).filter_by(organization_id=org.id, key=pr.key).one()
        assert row.kind == pr.kind
        if pr.kind == "executable":
            assert row.semgrep_yaml == pr.semgrep_yaml and row.guidance == pr.guidance.strip()
        else:
            assert row.semgrep_yaml is None and row.guidance == pr.guidance.strip()


@pytest.mark.parametrize("state", [
    dict(title="Edited"), dict(enabled=False), dict(status="rejected", enabled=False),
    dict(status="suggested", origin="suggested"),
])
def test_adopt_never_overwrites(session, state):
    org = get_or_create_default_org(session)
    first = PACKS["python-core"].rules[0]
    mk_rule(session, org.id, key=first.key, **state)
    res = adopt_pack(session, org.id, "python-core", now=NOW)
    assert res.skipped == 1 and res.created == len(PACKS["python-core"].rules) - 1
    row = session.query(StandardRule).filter_by(organization_id=org.id, key=first.key).one()
    for k, v in state.items():
        assert getattr(row, k) == v
    assert row.origin != "starter" or state.get("origin") == "starter"
    assert row.guidance == "Do the thing."


def test_adopt_unknown_pack_raises(session):
    org = get_or_create_default_org(session)
    with pytest.raises(KeyError):
        adopt_pack(session, org.id, "nope", now=NOW)


def test_adopt_is_atomic(session, monkeypatch):
    org = get_or_create_default_org(session)
    real = service.validate_rule_fields
    calls = []

    def boom(**kw):
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("broken pack")
        return real(**kw)

    monkeypatch.setattr(service, "validate_rule_fields", boom)
    with pytest.raises(RuntimeError):
        adopt_pack(session, org.id, "python-core", now=NOW)
    assert session.query(StandardRule).filter_by(organization_id=org.id).count() == 0


def test_adopt_org_scoped(session):
    org = get_or_create_default_org(session)
    other = Organization(name="Other")
    session.add(other)
    session.flush()
    adopt_pack(session, other.id, "python-core", now=NOW)
    res = adopt_pack(session, org.id, "python-core", now=NOW)
    assert res.skipped == 0


def test_non_active_project_row_never_shadows_org_rule(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="k1", title="Org")
    mk_rule(session, org.id, p, key="k1", title="Sug", status="suggested", origin="suggested",
            enabled=False)
    mk_rule(session, org.id, p, key="k2", title="Rej", status="rejected", enabled=False)
    mk_rule(session, org.id, key="k2", title="Org2")
    mk_rule(session, org.id, p, key="k3", title="Sug3", status="suggested", origin="suggested")
    got = {r.key: r.title for r in effective_rules(session, p)}
    assert got == {"k1": "Org", "k2": "Org2"}


def test_unknown_only_ecosystems_filter_everything(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_snapshot(session, p, ["go"])
    mk_rule(session, org.id, key="py")
    assert effective_rules(session, p) == []


def test_override_over_non_active_project_row_raises(session):
    org = get_or_create_default_org(session)
    p = mk_project(session)
    mk_rule(session, org.id, key="k1")
    row = mk_rule(session, org.id, p, key="k1", status="suggested", origin="suggested",
                  enabled=False)
    with pytest.raises(service.NotActive):
        service.override_rule(session, p, key="k1", enabled=True, severity="high", now=NOW)
    session.refresh(row)
    assert row.enabled is False and row.severity == "medium"


def _race_keys(monkeypatch, session, org_id):
    real = service._org_keys
    calls = []

    def racing(sess, oid):
        calls.append(1)
        keys = real(sess, oid)
        if len(calls) == 1:
            mk_rule(sess, oid, key=PACKS["python-core"].rules[1].key, origin="custom")
        return keys

    monkeypatch.setattr(service, "_org_keys", racing)
    return calls


def test_adopt_race_retries_once_and_skips(session, monkeypatch):
    org = get_or_create_default_org(session)
    calls = _race_keys(monkeypatch, session, org.id)
    n = len(PACKS["python-core"].rules)
    res = adopt_pack(session, org.id, "python-core", now=NOW)
    assert len(calls) == 2
    assert (res.created, res.skipped) == (n - 1, 1)
    assert session.query(StandardRule).filter_by(organization_id=org.id).count() == n


def test_adopt_race_persisting_raises_conflict(session, monkeypatch):
    org = get_or_create_default_org(session)
    # both attempts read a stale (empty) key set -> conflict twice
    monkeypatch.setattr(
        service, "_org_keys", lambda sess, oid: set()
    )
    mk_rule(session, org.id, key=PACKS["python-core"].rules[1].key)
    with pytest.raises(service.AdoptConflict):
        adopt_pack(session, org.id, "python-core", now=NOW)
    assert session.query(StandardRule).filter_by(organization_id=org.id).count() == 1


def test_update_rule_enabled_none_keeps_value(session):
    org = get_or_create_default_org(session)
    row = mk_rule(session, org.id, key="key-1", enabled=False)
    service.update_rule(
        session, row, title="T2", kind="guidance", ecosystem="python", severity="low",
        guidance="g", semgrep_yaml=None, enabled=None, now=NOW,
    )
    assert row.enabled is False and row.title == "T2"
