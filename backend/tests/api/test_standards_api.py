"""Task 4 (Plan 3B): /standards API."""

import json
import secrets
import uuid
from datetime import datetime, timezone

import pytest

from app.auth import create_token
from app.config import get_settings
from app.models import Organization, StandardRule
from app.org import get_or_create_default_org
from app.standards.packs import PACKS
from app.standards.rules import MESSAGES
from tests.standards.test_service import BODY, mk_project, mk_rule, mk_snapshot

RULE_FIELDS = {
    "id", "project_id", "key", "title", "kind", "ecosystem", "severity", "guidance",
    "semgrep_yaml", "enabled", "status", "origin", "pack", "updated_at", "scope",
}
HOSTILE = "<script>ghp_SECRETTOKEN1234567890</script>"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))


@pytest.fixture
def api(client):
    client.headers["Authorization"] = f"Bearer {create_token()}"
    return client


@pytest.fixture
def org(session):
    return get_or_create_default_org(session)


def other_org(session):
    o = Organization(name="Other" + secrets.token_hex(3))
    session.add(o)
    session.flush()
    return o


def body(**kw):
    d = dict(
        key="my-rule", title="My rule", kind="guidance", ecosystem="python",
        severity="medium", guidance="Be careful.",
    )
    d.update(kw)
    return d


def count(session):
    return session.query(StandardRule).count()


def test_packs_and_adopt(api, session):
    r = api.get("/standards/packs")
    assert r.status_code == 200 and len(r.json()) == len(PACKS)
    a = api.post("/standards/packs/python-core/adopt")
    assert a.status_code == 200
    n = len(PACKS["python-core"].rules)
    assert a.json() == {"created": n, "skipped": 0}
    assert api.post("/standards/packs/python-core/adopt").json() == {"created": 0, "skipped": n}
    r = api.post("/standards/packs/nope/adopt")
    assert r.status_code == 404 and r.json() == {"detail": "pack not found"}


def test_create_and_list_shape(api, session):
    r = api.post("/standards", json=body())
    assert r.status_code == 201
    j = r.json()
    assert set(j) == RULE_FIELDS
    assert j["origin"] == "custom" and j["status"] == "active" and j["enabled"] is True
    assert j["project_id"] is None and j["scope"] is None and j["pack"] is None
    assert "organization_id" not in j
    lst = api.get("/standards")
    assert lst.status_code == 200 and [x["key"] for x in lst.json()] == ["my-rule"]
    assert all(set(x) == RULE_FIELDS for x in lst.json())
    assert "organization_id" not in json.dumps(lst.json())


def test_create_executable_stores_body_and_updated_at(api, session):
    r = api.post("/standards", json=body(
        key="no-eval", kind="executable", semgrep_yaml=BODY, guidance="why"))
    assert r.status_code == 201
    j = r.json()
    assert j["semgrep_yaml"] == BODY and j["guidance"] == "why"
    ts = datetime.fromisoformat(j["updated_at"])
    assert ts.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 60


def test_create_project_level_and_409(api, session, org):
    p = mk_project(session)
    r = api.post("/standards", json=body(project_id=str(p.id)))
    assert r.status_code == 201 and r.json()["project_id"] == str(p.id)
    dup = api.post("/standards", json=body(project_id=str(p.id)))
    assert dup.status_code == 409 and dup.json() == {"detail": "key exists"}
    # same key at org level is a separate key space
    assert api.post("/standards", json=body()).status_code == 201
    dup = api.post("/standards", json=body())
    assert dup.status_code == 409 and dup.json() == {"detail": "key exists"}


def test_create_unknown_project_404(api):
    r = api.post("/standards", json=body(project_id=str(uuid.uuid4())))
    assert r.status_code == 404


RULE_ERRORS = [
    (dict(key="Bad Key"), "bad_key"),
    (dict(title=""), "bad_title"),
    (dict(kind="other"), "bad_kind"),
    (dict(severity="urgent"), "bad_severity"),
    (dict(ecosystem="cobol"), "bad_ecosystem"),
    (dict(guidance=None), "bad_guidance"),
    (dict(kind="executable", guidance=None, semgrep_yaml="a: &x 1\nb: *x\n"), "bad_yaml"),
    (dict(kind="executable", guidance=None, semgrep_yaml="id: x\nlanguages: [python]\n"),
     "forbidden_key"),
    (dict(kind="executable", guidance=None, semgrep_yaml="languages: [python]\n"), "bad_pattern"),
    (dict(kind="executable", guidance=None,
          semgrep_yaml="languages: [python]\npattern-regex: '(a+)+'\n"), "bad_regex"),
    (dict(kind="executable", guidance=None,
          semgrep_yaml="languages: [cobol]\npattern: x\n"), "bad_language"),
]


@pytest.mark.parametrize("override,code", RULE_ERRORS)
def test_rule_error_mapping_exact_json(api, session, override, code):
    before = count(session)
    r = api.post("/standards", json=body(**override))
    assert r.status_code == 422
    assert r.json() == {"detail": MESSAGES[code], "code": code}
    assert count(session) == before


def test_hostile_rule_text_never_echoed(api, session):
    r = api.post("/standards", json=body(
        kind="executable", guidance=None,
        semgrep_yaml="languages: [python]\npattern: x\nid: " + HOSTILE))
    assert r.status_code == 422
    assert "SECRETTOKEN" not in r.text and "<script>" not in r.text
    r = api.post("/standards/validate", json={"kind": "executable", "semgrep_yaml": HOSTILE})
    assert r.status_code == 422 and "SECRETTOKEN" not in r.text


def test_hostile_body_wrong_type_not_echoed(api, session):
    big = HOSTILE + ("y" * 5000)
    for payload in (
        body(semgrep_yaml=[big]),
        body(semgrep_yaml={"a": big}),
        {**body(), big[:200]: big},
        body(enabled=big),
    ):
        r = api.post("/standards", json=payload)
        assert r.status_code == 422
        assert "SECRETTOKEN" not in r.text and len(r.text) < 2000
        j = r.json()
        assert set(j) == {"detail"}
        assert all(set(e) == {"loc", "msg", "type"} for e in j["detail"])
    r = api.post("/standards", content=("{" + HOSTILE).encode(),
                 headers={"content-type": "application/json"})
    assert r.status_code == 422 and "SECRETTOKEN" not in r.text
    r = api.put(f"/standards/{uuid.uuid4()}", json={**body(), "semgrep_yaml": [big]})
    assert r.status_code == 422 and "SECRETTOKEN" not in r.text


def test_default_422_unchanged_elsewhere(api):
    # The stripping handler is scoped to the standards routes only.
    r = api.post("/projects", json={"name": "x", "source_type": "zip", "bogus": 1})
    assert r.status_code == 422 and "input" in r.json()["detail"][0]


def test_extra_field_and_missing_field_422(api):
    assert api.post("/standards", json={**body(), "organization_id": str(uuid.uuid4())}
                    ).status_code == 422
    b = body()
    del b["key"]
    assert api.post("/standards", json=b).status_code == 422


def test_malformed_uuid_422(api):
    h = "HOSTILEZZ"
    for m, path in (("get", f"/standards?project_id={h}"), ("put", f"/standards/{h}"),
                    ("patch", f"/standards/{h}"), ("delete", f"/standards/{h}"),
                    ("post", f"/standards/{h}/accept"), ("post", f"/standards/{h}/reject"),
                    ("post", f"/projects/{h}/standards/override"),
                    ("get", f"/standards?status={h}"), ("get", f"/standards?include={h}"),
                    ("get", f"/standards?kind={h}")):
        kw = {"json": {"enabled": True, "key": "abc"}} if m in ("put", "patch", "post") else {}
        r = getattr(api, m)(path, **kw)
        assert r.status_code == 422, path
        assert h not in r.text, path


def test_put_edits_and_changes_kind(api, session):
    rid = api.post("/standards", json=body()).json()["id"]
    r = api.put(f"/standards/{rid}", json=dict(
        title="New", kind="executable", ecosystem="php", severity="high", guidance="w",
        semgrep_yaml=BODY.replace("python", "php"), enabled=False))
    assert r.status_code == 200
    j = r.json()
    assert (j["title"], j["kind"], j["ecosystem"], j["severity"], j["enabled"]) == (
        "New", "executable", "php", "high", False)
    assert j["key"] == "my-rule" and j["status"] == "active"
    back = api.put(f"/standards/{rid}", json=dict(
        title="G", kind="guidance", ecosystem="python", severity="low", guidance="g"))
    assert back.json()["semgrep_yaml"] is None and back.json()["enabled"] is False  # kept


def test_put_validation_error_and_no_key_change(api, session):
    rid = api.post("/standards", json=body()).json()["id"]
    r = api.put(f"/standards/{rid}", json=dict(
        title="x", kind="guidance", ecosystem="python", severity="bad", guidance="g"))
    assert r.status_code == 422 and r.json()["code"] == "bad_severity"
    r = api.put(f"/standards/{rid}", json={**dict(
        title="x", kind="guidance", ecosystem="python", severity="low", guidance="g"),
        "key": "other"})
    assert r.status_code == 422


def test_put_enabled_omitted_keeps_stored_value(api, session):
    rid = api.post("/standards", json=body(enabled=False)).json()["id"]
    upd = dict(title="x", kind="guidance", ecosystem="python", severity="low", guidance="g")
    r = api.put(f"/standards/{rid}", json=upd)
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = api.put(f"/standards/{rid}", json={**upd, "enabled": True})
    assert r.json()["enabled"] is True


def test_put_suggested_stays_suggested(api, session, org):
    row = mk_rule(session, org.id, key="sug", status="suggested", origin="suggested",
                  enabled=False)
    r = api.put(f"/standards/{row.id}", json=dict(
        title="Edited", kind="guidance", ecosystem="python", severity="low", guidance="g",
        enabled=True))
    assert r.status_code == 200
    assert r.json()["status"] == "suggested" and r.json()["title"] == "Edited"
    row2 = mk_rule(session, org.id, key="rej", status="rejected", enabled=False)
    r = api.patch(f"/standards/{row2.id}", json={"enabled": True})
    assert r.status_code == 200 and r.json()["status"] == "rejected"


def test_patch(api, session):
    rid = api.post("/standards", json=body()).json()["id"]
    r = api.patch(f"/standards/{rid}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert r.json()["severity"] == "medium"
    r = api.patch(f"/standards/{rid}", json={"severity": "critical"})
    assert r.json()["severity"] == "critical" and r.json()["enabled"] is False
    assert api.patch(f"/standards/{rid}", json={}).status_code == 422
    assert api.patch(f"/standards/{rid}", json={"title": "x"}).status_code == 422
    r = api.patch(f"/standards/{rid}", json={"severity": "urgent"})
    assert r.status_code == 422 and r.json()["code"] == "bad_severity"


def test_delete_then_404(api, session):
    rid = api.post("/standards", json=body()).json()["id"]
    r = api.delete(f"/standards/{rid}")
    assert r.status_code == 204 and r.content == b""
    r = api.delete(f"/standards/{rid}")
    assert r.status_code == 404 and r.json() == {"detail": "rule not found"}
    assert api.put(f"/standards/{rid}", json=dict(
        title="x", kind="guidance", ecosystem="python", severity="low", guidance="g")
    ).status_code == 404


def test_delete_starter_and_suggested(api, session, org):
    api.post("/standards/packs/python-core/adopt")
    starter = session.query(StandardRule).filter_by(origin="starter").first()
    sug = mk_rule(session, org.id, key="sug", status="suggested", origin="suggested")
    assert api.delete(f"/standards/{starter.id}").status_code == 204
    assert api.delete(f"/standards/{sug.id}").status_code == 204


def test_accept_reject_state_machine(api, session, org):
    a = mk_rule(session, org.id, key="a-sug", status="suggested", origin="suggested",
                enabled=False)
    b = mk_rule(session, org.id, key="b-sug", status="suggested", origin="suggested",
                enabled=True)
    r = api.post(f"/standards/{a.id}/accept")
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["enabled"]) == ("active", True)
    r = api.post(f"/standards/{b.id}/reject")
    assert (r.json()["status"], r.json()["enabled"]) == ("rejected", False)
    for rid in (a.id, b.id):
        for act in ("accept", "reject"):
            r = api.post(f"/standards/{rid}/{act}")
            assert r.status_code == 409 and r.json() == {"detail": "not a suggestion"}
    plain = mk_rule(session, org.id, key="plain")
    assert api.post(f"/standards/{plain.id}/accept").status_code == 409
    assert api.post(f"/standards/{uuid.uuid4()}/accept").status_code == 404


def test_filters(api, session, org):
    p = mk_project(session)
    mk_rule(session, org.id, key="g1")
    mk_rule(session, org.id, key="x1", kind="executable", guidance=None, semgrep_yaml=BODY)
    mk_rule(session, org.id, key="s1", status="suggested", origin="suggested")
    mk_rule(session, org.id, p, key="proj1")
    keys = lambda r: [x["key"] for x in r.json()]  # noqa: E731
    assert keys(api.get("/standards")) == ["g1", "s1", "x1"]
    assert keys(api.get("/standards?status=suggested")) == ["s1"]
    assert keys(api.get("/standards?kind=executable")) == ["x1"]
    assert keys(api.get("/standards?status=active&kind=guidance")) == ["g1"]
    assert keys(api.get(f"/standards?project_id={p.id}")) == ["proj1"]
    assert api.get("/standards?status=bogus").status_code == 422
    assert api.get("/standards?include=bogus").status_code == 422


def test_effective_listing_with_scope(api, session, org):
    p = mk_project(session)
    mk_rule(session, org.id, key="a")
    mk_rule(session, org.id, key="b", severity="low")
    mk_rule(session, org.id, p, key="b", severity="high")
    mk_rule(session, org.id, key="c", enabled=False)
    mk_rule(session, org.id, key="d", status="suggested", origin="suggested")
    mk_rule(session, org.id, p, key="e", kind="executable", guidance=None, semgrep_yaml=BODY)
    r = api.get(f"/standards?project_id={p.id}&include=effective")
    assert r.status_code == 200
    got = [(x["key"], x["scope"], x["severity"]) for x in r.json()]
    assert got == [("a", "org", "medium"), ("b", "project", "high"), ("e", "project", "medium")]
    assert all(set(x) == RULE_FIELDS for x in r.json())
    r = api.get(f"/standards?project_id={p.id}&include=effective&kind=executable")
    assert [x["key"] for x in r.json()] == ["e"]
    assert api.get(f"/standards?project_id={p.id}&include=effective&status=suggested"
                   ).json() == []
    assert api.get("/standards?include=effective").status_code == 422
    # ecosystem filter
    mk_snapshot(session, p, ["php"])
    assert api.get(f"/standards?project_id={p.id}&include=effective").json() == []


def test_override_create_update_and_effective(api, session, org):
    p = mk_project(session)
    o = mk_rule(session, org.id, key="k1", severity="low", origin="starter", pack="python-core")
    r = api.post(f"/projects/{p.id}/standards/override", json={"key": "k1", "enabled": False})
    assert r.status_code == 200
    j = r.json()
    assert set(j) == RULE_FIELDS and j["project_id"] == str(p.id)
    assert j["enabled"] is False and j["severity"] == "low"
    assert (j["origin"], j["pack"], j["title"], j["guidance"]) == (
        "starter", "python-core", o.title, o.guidance)
    assert j["id"] != str(o.id)
    assert api.get(f"/standards?project_id={p.id}&include=effective").json() == []
    r2 = api.post(f"/projects/{p.id}/standards/override",
                  json={"key": "k1", "enabled": True, "severity": "high"})
    assert r2.json()["id"] == j["id"] and r2.json()["severity"] == "high"
    assert session.query(StandardRule).filter_by(key="k1").count() == 2
    eff = api.get(f"/standards?project_id={p.id}&include=effective").json()
    assert [(x["scope"], x["severity"]) for x in eff] == [("project", "high")]
    # org rule untouched
    session.refresh(o)
    assert o.enabled and o.severity == "low"


def test_override_disabled_org_rule(api, session, org):
    p = mk_project(session)
    mk_rule(session, org.id, key="k1", enabled=False)
    r = api.post(f"/projects/{p.id}/standards/override", json={"key": "k1", "enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert len(api.get(f"/standards?project_id={p.id}&include=effective").json()) == 1


def test_override_errors(api, session, org):
    p = mk_project(session)
    assert api.post(f"/projects/{p.id}/standards/override", json={"key": "nope", "enabled": True}
                    ).json() == {"detail": "rule not found"}
    mk_rule(session, org.id, p, key="proj-only")
    r = api.post(f"/projects/{p.id}/standards/override", json={"key": "proj-only", "enabled": True})
    assert r.status_code == 404 and r.json() == {"detail": "rule not found"}
    mk_rule(session, org.id, key="sug", status="suggested", origin="suggested")
    assert api.post(f"/projects/{p.id}/standards/override", json={"key": "sug", "enabled": True}
                    ).status_code == 404
    mk_rule(session, org.id, key="k1")
    assert api.post(f"/projects/{p.id}/standards/override", json={"key": "k1"}).status_code == 422
    r = api.post(f"/projects/{p.id}/standards/override", json={"key": "k1", "severity": "bad"})
    assert r.status_code == 422 and r.json()["code"] == "bad_severity"
    assert api.post(f"/projects/{p.id}/standards/override",
                    json={"key": "k1", "enabled": True, "x": 1}).status_code == 422
    r = api.post(f"/projects/{uuid.uuid4()}/standards/override", json={"key": "k1", "enabled": True})
    assert r.status_code == 404


def test_delete_org_rule_keeps_project_only_rule_in_effective(api, session, org):
    p = mk_project(session)
    o = mk_rule(session, org.id, key="k1")
    mk_rule(session, org.id, p, key="k1", title="Proj")
    api.delete(f"/standards/{o.id}")
    eff = api.get(f"/standards?project_id={p.id}&include=effective").json()
    assert [(x["title"], x["scope"]) for x in eff] == [("Proj", "project")]


def test_validate_dry_run(api, session):
    before = count(session)
    r = api.post("/standards/validate", json={"kind": "executable", "semgrep_yaml": BODY})
    assert r.status_code == 200
    j = r.json()
    assert set(j) == {"ok", "canonical_yaml"} and j["ok"] is True
    assert "standards.validate-only" in j["canonical_yaml"]
    r = api.post("/standards/validate", json={"kind": "guidance", "guidance": "text"})
    assert r.json() == {"ok": True, "canonical_yaml": None}
    r = api.post("/standards/validate", json={"kind": "executable"})
    assert r.status_code == 422 and r.json() == {
        "detail": MESSAGES["bad_yaml"], "code": "bad_yaml"}
    r = api.post("/standards/validate", json={"kind": "guidance", "key": "BAD"})
    assert r.json()["code"] == "bad_key"
    assert api.post("/standards/validate", json={}).status_code == 422
    assert count(session) == before


def test_cross_org_404s(api, session, org):
    other = other_org(session)
    op = mk_project(session, other)
    orule = mk_rule(session, other.id, key="theirs")
    mk_rule(session, other.id, op, key="theirs-proj")
    nf = {"detail": "rule not found"}
    upd = dict(title="x", kind="guidance", ecosystem="python", severity="low", guidance="g")
    assert api.put(f"/standards/{orule.id}", json=upd).json() == nf
    assert api.patch(f"/standards/{orule.id}", json={"enabled": False}).json() == nf
    assert api.delete(f"/standards/{orule.id}").json() == nf
    assert api.post(f"/standards/{orule.id}/accept").json() == nf
    assert api.post(f"/standards/{orule.id}/reject").json() == nf
    for r in (
        api.get(f"/standards?project_id={op.id}"),
        api.get(f"/standards?project_id={op.id}&include=effective"),
        api.post("/standards", json=body(project_id=str(op.id))),
        api.post(f"/projects/{op.id}/standards/override", json={"key": "theirs", "enabled": True}),
    ):
        assert r.status_code == 404 and r.json() == {"detail": "Project not found"}
    assert api.get("/standards").json() == []
    assert session.get(StandardRule, orule.id) is not None


def test_no_organization_id_anywhere(api, session, org):
    api.post("/standards/packs/python-core/adopt")
    p = mk_project(session)
    texts = [
        api.get("/standards").text,
        api.get(f"/standards?project_id={p.id}&include=effective").text,
        api.post("/standards", json=body()).text,
    ]
    assert all("organization_id" not in t for t in texts)


def test_401_without_auth(client, session, monkeypatch):
    monkeypatch.setattr(get_settings(), "jwt_secret", secrets.token_hex(32))
    rid, pid = uuid.uuid4(), uuid.uuid4()
    calls = [
        ("get", "/standards/packs", None),
        ("post", "/standards/packs/python-core/adopt", None),
        ("get", "/standards", None),
        ("post", "/standards", body()),
        ("post", "/standards/validate", {"kind": "guidance"}),
        ("put", f"/standards/{rid}", body()),
        ("patch", f"/standards/{rid}", {"enabled": True}),
        ("delete", f"/standards/{rid}", None),
        ("post", f"/standards/{rid}/accept", None),
        ("post", f"/standards/{rid}/reject", None),
        ("post", f"/projects/{pid}/standards/override", {"key": "k1", "enabled": True}),
        ("get", f"/projects/{pid}/standards/recommendations", None),
        ("post", f"/projects/{pid}/standards/suggest", None),
    ]
    for m, path, js in calls:
        r = getattr(client, m)(path, **({"json": js} if js is not None else {}))
        assert r.status_code == 401, (m, path)
    assert count(session) == 0


def test_non_active_project_row_does_not_hide_org_rule(api, session, org):
    p = mk_project(session)
    mk_rule(session, org.id, key="k1", title="Org")
    mk_rule(session, org.id, p, key="k1", status="suggested", origin="suggested", enabled=False)
    eff = api.get(f"/standards?project_id={p.id}&include=effective").json()
    assert [(x["title"], x["scope"]) for x in eff] == [("Org", "org")]


@pytest.mark.parametrize("status", ["suggested", "rejected"])
def test_override_over_non_active_project_row_409(api, session, org, status):
    p = mk_project(session)
    mk_rule(session, org.id, key="k1")
    row = mk_rule(session, org.id, p, key="k1", status=status, origin="suggested",
                  enabled=False)
    r = api.post(f"/projects/{p.id}/standards/override",
                 json={"key": "k1", "enabled": True, "severity": "high"})
    assert r.status_code == 409 and r.json() == {"detail": "rule is not active"}
    session.refresh(row)
    assert row.enabled is False and row.severity == "medium" and row.status == status


def test_adopt_conflict_409(api, session, org, monkeypatch):
    from app.standards import service as svc

    def boom(*a, **k):
        raise svc.AdoptConflict()

    monkeypatch.setattr(svc, "adopt_pack", boom)
    r = api.post("/standards/packs/python-core/adopt")
    assert r.status_code == 409 and r.json() == {"detail": "adopt in progress"}


def test_huge_yaml_rejected_at_model_level_without_echo(api, session):
    huge = "SECRETTOKEN" + "y" * 1_000_000
    before = count(session)
    for path, payload in (
        ("/standards", body(kind="executable", guidance=None, semgrep_yaml=huge)),
        ("/standards/validate", {"kind": "executable", "semgrep_yaml": huge}),
    ):
        r = api.post(path, json=payload)
        assert r.status_code == 422
        assert "SECRETTOKEN" not in r.text and len(r.text) < 1000
        assert set(r.json()) == {"detail"}
        assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])
    assert count(session) == before


def test_length_boundaries(api, session):
    pad = lambda n: BODY + "#" * (n - len(BODY) - 1) + "\n"  # noqa: E731
    ok = api.post("/standards/validate", json={"kind": "executable", "semgrep_yaml": pad(8000)})
    assert ok.status_code == 200
    over = api.post("/standards/validate", json={"kind": "executable", "semgrep_yaml": pad(8001)})
    assert over.status_code == 422 and "detail" in over.json() and "code" not in over.json()
    cases = [
        ("title", "t" * 121), ("key", "k" * 65), ("kind", "g" * 17), ("ecosystem", "p" * 17),
        ("severity", "m" * 17), ("guidance", "g" * 1501),
    ]
    for field, value in cases:
        r = api.post("/standards", json=body(**{field: value}))
        assert r.status_code == 422 and "code" not in r.json(), field
        assert value not in r.text
    r = api.post("/standards", json=body(title="t" * 120, guidance="g" * 1500, key="k" * 64))
    assert r.status_code == 201  # the maximum lengths are accepted
    r = api.patch(f"/standards/{uuid.uuid4()}", json={"severity": "m" * 17})
    assert r.status_code == 422 and "code" not in r.json()
    r = api.post(f"/projects/{uuid.uuid4()}/standards/override",
                 json={"key": "k" * 65, "enabled": True})
    assert r.status_code == 422


# ---- Task 7: recommendations and AI-drafted suggestions ----


def test_recommendations_route(api, session, org):
    p = mk_project(session)
    r = api.get(f"/projects/{p.id}/standards/recommendations")
    assert r.status_code == 200 and r.json() == []
    mk_snapshot(session, p, ["python"])
    r = api.get(f"/projects/{p.id}/standards/recommendations")
    assert r.json() == [{
        "pack_id": "python-core", "ecosystem": "python",
        "title": PACKS["python-core"].title,
        "reason": "python detected in the latest snapshot",
    }]
    api.post("/standards/packs/python-core/adopt")
    assert api.get(f"/projects/{p.id}/standards/recommendations").json() == []
    assert api.get(f"/projects/{uuid.uuid4()}/standards/recommendations").status_code == 404
    op = mk_project(session, other_org(session))
    r = api.get(f"/projects/{op.id}/standards/recommendations")
    assert r.status_code == 404 and r.json() == {"detail": "Project not found"}


@pytest.fixture
def ai_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ai_provider", "anthropic")
    monkeypatch.setattr(s, "standards_enabled", True)
    return s


def _jobs(session):
    from app.models import Job

    return session.query(Job).filter_by(kind="suggest_standards").all()


def test_suggest_route_queues_and_dedupes(api, session, org, ai_on):
    p = mk_project(session)
    mk_snapshot(session, p, ["python"])
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 202
    j = r.json()
    assert j["queued"] is True and set(j) == {"queued", "job_id"}
    (job,) = _jobs(session)
    assert str(job.id) == j["job_id"]
    assert job.dedupe_key == f"suggest:{p.id}" and job.payload == {"project_id": str(p.id)}
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "suggestion in progress"}
    assert len(_jobs(session)) == 1
    # Another project has its own key.
    p2 = mk_project(session, name="p2")
    mk_snapshot(session, p2, ["python"])
    assert api.post(f"/projects/{p2.id}/standards/suggest").status_code == 202
    # Once the job is finished a new one may be queued.
    job.status = "done"
    session.flush()
    assert api.post(f"/projects/{p.id}/standards/suggest").status_code == 202


def test_suggest_route_409s(api, session, org, ai_on, monkeypatch):
    p = mk_project(session)
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "no snapshot"}
    mk_snapshot(session, p, ["python"], status="failed")
    assert api.post(f"/projects/{p.id}/standards/suggest").json() == {"detail": "no snapshot"}
    mk_snapshot(session, p, ["python"])
    monkeypatch.setattr(ai_on, "ai_provider", " ")
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "not enabled"}
    monkeypatch.setattr(ai_on, "ai_provider", "anthropic")
    monkeypatch.setattr(ai_on, "standards_enabled", False)
    assert api.post(f"/projects/{p.id}/standards/suggest").json() == {"detail": "not enabled"}
    monkeypatch.setattr(ai_on, "standards_enabled", True)
    p.privacy_mode = "tools_only"
    session.flush()
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "privacy mode"}
    assert _jobs(session) == []


def test_suggest_route_404s(api, session, org, ai_on):
    assert api.post(f"/projects/{uuid.uuid4()}/standards/suggest").status_code == 404
    op = mk_project(session, other_org(session))
    mk_snapshot(session, op, ["python"])
    r = api.post(f"/projects/{op.id}/standards/suggest")
    assert r.status_code == 404 and r.json() == {"detail": "Project not found"}
    assert _jobs(session) == []


def test_suggested_project_rules_listed_by_status(api, session, org):
    p = mk_project(session)
    mk_rule(session, org.id, p, key="sug-a", status="suggested", origin="suggested",
            enabled=False)
    mk_rule(session, org.id, p, key="active-a")
    r = api.get(f"/standards?project_id={p.id}&status=suggested")
    assert [(x["key"], x["status"], x["enabled"]) for x in r.json()] == [
        ("sug-a", "suggested", False)]
    assert api.get(f"/standards?project_id={p.id}&include=effective").json()[0]["key"] == (
        "active-a")


# ---- Task 7 fix round 1 ----


def test_accept_refused_when_org_rule_active_409(api, session, org):
    p = mk_project(session)
    pack_key = PACKS["python-core"].rules[0].key
    row = mk_rule(session, org.id, p, key=pack_key, status="suggested", origin="suggested",
                  enabled=False)
    api.post("/standards/packs/python-core/adopt")
    r = api.post(f"/standards/{row.id}/accept")
    assert r.status_code == 409 and r.json() == {"detail": "key exists at org level"}
    session.refresh(row)
    assert (row.status, row.enabled) == ("suggested", False)
    assert api.post(f"/standards/{row.id}/reject").json()["status"] == "rejected"


def test_suggest_route_needs_import_snapshot_and_room(api, session, org, ai_on):
    from tests.standards.test_suggest import DictStore, pr_snapshot

    p = mk_project(session)
    pr_snapshot(session, p, DictStore(), {})
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "no source files"}
    mk_snapshot(session, p, ["python"], age=30)
    for i in range(8):
        mk_rule(session, org.id, p, key=f"pend-{i}", status="suggested", origin="suggested",
                enabled=False)
    r = api.post(f"/projects/{p.id}/standards/suggest")
    assert r.status_code == 409 and r.json() == {"detail": "too many pending suggestions"}
    assert _jobs(session) == []
    session.query(StandardRule).filter_by(key="pend-0").one().status = "rejected"
    session.flush()
    assert api.post(f"/projects/{p.id}/standards/suggest").status_code == 202
