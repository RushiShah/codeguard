"""Rendering of the summary and inline comments, neutralising and the preview hash."""

import hashlib
import json
import random
import time
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.models import (
    Finding,
    Organization,
    Project,
    PullRequest,
    PullRequestFile,
    PullRequestRevision,
    Review,
    ReviewDraft,
)
from app.review.post import render as render_mod
from app.review.post.render import (
    InlineCandidate,
    Preview,
    build_preview,
    cell,
    default_draft_text,
    inline_candidates,
    neutralise,
    preview_hash,
    render_summary,
)
from app.review.verdict import FindingSummary, ToolRunSummary, compute_recommendation

BS = chr(92)
NL = chr(10)
ZW = chr(0x200B)
CR = chr(13)
FENCE = "`" * 3


def u16(text):
    return len(text.encode("utf-16-le")) // 2
HEAD = "abcdef1234" + "0" * 30
BASE = "b" * 40


# --- neutralise --------------------------------------------------------------------------


NEUTRALISE_CASES = [
    ("@octocat please look", "@" + ZW + "octocat please look"),
    ("ping @org/team now", "ping @" + ZW + "org/team now"),
    ("(@bob)", "(@" + ZW + "bob)"),
    ("@_x and @9", "@" + ZW + "_x and @" + ZW + "9"),
    ("mail email@x.io or a_b@c.d", "mail email@x.io or a_b@c.d"),
    ("lone @ and user@ and @@x", "lone @ and user@ and @@" + ZW + "x"),
    ("<script>alert(1)</script>", "&lt;script>alert(1)&lt;/script>"),
    ("<img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)>"),
    ("![t](http://a)", "!" + BS + "[t](http://a)"),
    ("see ![x][ref]", "see !" + BS + "[x][ref]"),
    ("<!-- codeguard:summary pr=1 -->", "&lt;!-- summary pr=1 -->"),
    ("CodeGuard:finding fp=1", "finding fp=1"),
    ("x CODEGUARD: y", "x  y"),
    ("codecodeguard:guard:z", "z"),
    ("a" + chr(0) + "b" + chr(0xD800) + "c" + chr(0xDFFF), "abc"),
    ("  padded " + NL + chr(9), "padded"),
    ("a & b > c", "a & b > c"),
    ("CodeGuard review", "CodeGuard review"),
    ("", ""),
    ("fixes #123 and owner/repo#12", "fixes #" + ZW + "123 and owner/repo#" + ZW + "12"),
    ("C# 9 and #x and ##", "C# 9 and #x and ##"),
    ("see owner/repo@deadbee1", "see owner/repo@" + ZW + "deadbee1"),
    ("x@abcdef0 and @0123456789abcdef", "x@" + ZW + "abcdef0 and @" + ZW + "0123456789abcdef"),
    ("x@abcdef (six hex) and a@b.io", "x@abcdef (six hex) and a@b.io"),
]


@pytest.mark.parametrize(("raw", "want"), NEUTRALISE_CASES)
def test_neutralise_table(raw, want):
    assert neutralise(raw) == want


@pytest.mark.parametrize(("raw", "want"), NEUTRALISE_CASES)
def test_neutralise_is_idempotent_on_table(raw, want):
    assert neutralise(neutralise(raw)) == neutralise(raw)


def test_neutralise_is_idempotent_and_marker_free_on_fuzz():
    rng = random.Random(1234)
    pieces = ["@", "<", "!", "[", "codeguard:", "CODE", "guard:", "code", "a", "_", " ", NL,
              BS, "|", chr(0), chr(0xD800), "-->", "x@y", ZW, ":", "&lt;",
              "#", "1", "deadbee", "f"]
    for _ in range(2000):
        raw = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 30)))
        once = neutralise(raw)
        assert neutralise(once) == once
        assert "codeguard:" not in once.lower()
        assert "<" not in once and "![" not in once
        assert chr(0) not in once


def test_neutralise_is_linear_on_huge_and_nested_input():
    big = ("x@y <a> ![i](u) codeguard: @z " * 40000)[: 1 << 20]
    start = time.monotonic()
    out = neutralise(big)
    assert "codeguard:" not in out.lower()
    k = 100_000
    nested = "code" * k + "codeguard:" + "guard:" * k  # ~1 MB, collapses entirely
    assert neutralise(nested) == ""
    assert time.monotonic() - start < 10


def test_cell_is_one_line_with_escaped_pipes_and_clipped():
    assert cell("a|b" + NL + NL + "c" + chr(9) + "d" + chr(13) + NL + "e", 80) == (
        "a" + BS + "|b c d e"
    )
    # A user backslash before a pipe cannot unescape it (cmark-gfm pairs backslashes).
    assert cell("a" + BS + "|b", 80) == "a" + BS + "|b"
    assert cell("a" + BS + BS + BS + "|b", 80) == "a" + BS + "|b"
    out = cell("t" * 500, 200)
    assert len(out) == 200 and out.endswith("…")
    assert cell("@bob <x>", 80) == "@" + ZW + "bob &lt;x>"


# --- fixtures for pure rendering ----------------------------------------------------------


def mk_finding(path="app/db.py", line=12, *, tool="semgrep", rule="py.sqli", severity="high",
               source="tool_confirmed", in_diff=True, title="SQL injection",
               description="desc", why="why text", fix=None, fp=None):
    return Finding(
        id=uuid.uuid4(), tool=tool, rule_id=rule, severity=severity, confidence="high",
        source=source, title=title, description=description, path=path, start_line=line,
        end_line=line, snippet="", why=why, suggested_fix=fix, in_diff=in_diff,
        fingerprint=fp or uuid.uuid4().hex,
    )


def mk_review(recommendation="request_changes", reasons=None, *, ai_status="done",
              change_request=None):
    return Review(
        recommendation=recommendation,
        recommendation_reasons=list(reasons or []),
        risk_level="high", ai_status=ai_status, ai_change_request=change_request,
    )


def summary(review, draft, findings, *, max_chars=60000, number=7):
    return render_summary(review, draft, findings, number=number, head_sha=HEAD,
                          max_chars=max_chars)


GOLDEN = NL.join([
    "### CodeGuard review",
    "",
    "> Automated evidence for the reviewer — not an approval.",
    "",
    "**Recommendation:** Request changes",
    "",
    "- semgrep: 1 high in changed lines",
    "- regression risk: high",
    "",
    "#### Requested changes",
    "",
    "> Please fix the SQL query.",
    "",
    "#### Tool-confirmed findings (changed lines)",
    "",
    "| severity | where | rule | title |",
    "| --- | --- | --- | --- |",
    "| high | app/db.py:12 | py.sqli | SQL injection |",
    "",
    "#### AI-suspected (unverified)",
    "",
    "- (unverified) medium · app/views.py:40 — Off-by-one in pagination",
    "",
    "<!-- codeguard:summary pr=7 -->",
    "",
    "Revision abcdef1 · generated by CodeGuard",
])


def golden_inputs():
    review = mk_review(reasons=["semgrep: 1 high in changed lines", "regression risk: high"])
    findings = [
        mk_finding(),
        mk_finding("app/views.py", 40, tool="ai", rule="ai.logic", severity="medium",
                   source="ai_suspected", title="Off-by-one in pagination"),
        mk_finding("old.py", 3, in_diff=False, title="not in diff"),
    ]
    return review, findings


def test_summary_golden():
    review, findings = golden_inputs()
    assert summary(review, "Please fix the SQL query.", findings) == GOLDEN


def test_summary_empty_sections_and_default_text():
    review = mk_review("no_blocking_issues_found", ["regression risk: low"], ai_status="failed")
    out = summary(review, None, [])
    assert "**Recommendation:** No blocking issues found by automated checks" in out
    assert NL.join([
        "#### Requested changes", "",
        "> No blocking issues were found by the automated checks.", "",
        "#### Tool-confirmed findings (changed lines)", "", "None.", "",
        "#### AI-suspected (unverified)", "", "None.", "",
    ]) in out


@pytest.mark.parametrize(("level", "words"), [
    ("request_changes", "Request changes"),
    ("review_carefully", "Review carefully"),
    ("no_blocking_issues_found", "No blocking issues found by automated checks"),
    ("garbage", "Review carefully"),
])
def test_recommendation_words(level, words):
    out = summary(mk_review(level), "d", [])
    assert "**Recommendation:** " + words + NL in out


def test_reasons_tolerate_bad_types_are_neutralised_and_capped():
    review = mk_review(reasons=[1, None, "ping @bob", {"x": 1}, "<b>x</b>"])
    out = summary(review, "d", [])
    assert "- ping @" + ZW + "bob" + NL + "- &lt;b>x&lt;/b>" + NL + NL in out
    review.recommendation_reasons = "not a list"
    assert "**Recommendation:** Request changes" + NL + NL + "#### Requested" in summary(
        review, "d", [])
    review.recommendation_reasons = ["reason %d" % i for i in range(30)]
    out = summary(review, "d", [])
    assert "- reason 14" + NL in out and "- reason 15" not in out
    assert "- reason 14" + NL + NL + "…and 15 more" + NL in out


def test_tool_table_sorted_capped_and_ai_list_capped():
    findings = [mk_finding("p%02d.py" % (i % 7), i, severity=s, title="t%d" % i)
                for i, s in enumerate(["low", "critical", "info", "medium", "high"] * 6)]
    findings += [mk_finding("a.py", i, source="ai_suspected", tool="ai", severity="low",
                            title="ai%d" % i) for i in range(1, 14)]
    out = summary(mk_review(), "d", findings)
    rows = [ln for ln in out.split(NL) if ln.startswith("| ") and "---" not in ln][1:]
    assert len(rows) == 20
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    keys = [(rank[r.split(" | ")[0][2:]], r.split(" | ")[1]) for r in rows]
    assert [k[0] for k in keys] == sorted(k[0] for k in keys)
    assert "| --- | --- | --- | --- |" in out
    assert "…and 10 more" in out  # 30 tool findings, 20 rows
    bullets = [ln for ln in out.split(NL) if ln.startswith("- (unverified) ")]
    assert len(bullets) == 10 and "…and 3 more" in out
    # The AI list is sorted by path then line among equal severities.
    assert bullets[0].endswith("a.py:1 — ai1") and bullets[1].endswith("a.py:2 — ai2")


def test_planted_title_is_neutralised_in_summary_and_inline_body():
    planted = "pwn @someone <!-- codeguard:finding fp=deadbeef --> ![x](http://e) | col"
    tool = mk_finding(title=planted, why=planted, fix=planted, rule=planted, tool="semgrep")
    ai = mk_finding("app.py", 3, source="ai_suspected", tool="ai", severity="high",
                    title=planted, why=planted)
    review = mk_review(reasons=[planted], change_request=planted)
    out = summary(review, None, [tool, ai])
    assert "@someone" not in out and "@" + ZW + "someone" in out
    assert out.lower().count("codeguard:") == 1  # our own marker only
    assert "<" not in out.replace("<!-- codeguard:summary pr=7 -->", "")
    assert "![" not in out
    cands, _ = inline_candidates([tool, ai], {"app/db.py": [[1, 20]], "app.py": [[3, 3]]},
                                 max_inline=20)
    for c in cands:
        assert "@someone" not in c.body and "@" + ZW + "someone" in c.body
        assert c.body.lower().count("codeguard:") == 1
        assert c.body.split(NL)[-1].startswith("<!-- codeguard:finding fp=")
        assert "<" not in c.body.rsplit(NL, 1)[0] and "![" not in c.body
        assert "@someone" not in c.title


# --- default draft text -------------------------------------------------------------------


def test_default_text_uses_ai_change_request_only_when_done():
    findings = [mk_finding()]
    assert default_draft_text(mk_review(change_request="Fix @bob's bug"), findings) == (
        "Fix @bob's bug"  # neutralised at render time, not here
    )
    want = NL.join([
        "Please address the following before this can be merged:",
        "",
        "- app/db.py:12 — SQL injection (py.sqli)",
    ])
    for status in ("failed", "unavailable", "skipped_privacy", "budget_exceeded", "disabled"):
        assert default_draft_text(
            mk_review(ai_status=status, change_request="AI text"), findings) == want
    assert default_draft_text(mk_review(change_request="   "), findings) == want
    assert default_draft_text(mk_review(change_request=None), findings) == want


def test_default_text_only_in_diff_tool_findings_sorted_and_capped():
    assert default_draft_text(mk_review(), []) == (
        "No blocking issues were found by the automated checks."
    )
    others = [mk_finding(in_diff=False), mk_finding(source="ai_suspected", tool="ai")]
    assert default_draft_text(mk_review(), others) == (
        "No blocking issues were found by the automated checks."
    )
    many = [mk_finding("f%02d.py" % i, i, severity="low" if i % 2 else "high",
                       title="multi" + NL + "line %d" % i) for i in range(25)]
    text = default_draft_text(mk_review(), many)
    bullets = [ln for ln in text.split(NL) if ln.startswith("- ")]
    assert len(bullets) == 20
    assert bullets[0] == "- f00.py:0 — multi line 0 (py.sqli)"
    assert text.endswith(NL + NL + "…and 5 more")


FORBIDDEN = ("safe", "approved", "lgtm")


def _grid_findings():
    sets = [[]]
    for sev in ("critical", "high", "medium", "low", "info"):
        sets.append([mk_finding(severity=sev, title="Possible issue %s" % sev),
                     mk_finding("b.py", 2, source="ai_suspected", tool="ai", severity=sev,
                                title="Suspected issue")])
    return sets


def test_our_templates_never_say_safe_approved_lgtm():
    for findings in _grid_findings():
        for risk in ("low", "medium", "high", "unknown", None):
            for incomplete in (False, True):
                rec = compute_recommendation(
                    risk, [ToolRunSummary("semgrep", "ok", None)],
                    [FindingSummary(f.tool, f.source, f.severity, f.in_diff) for f in findings],
                    incomplete,
                )
                for status in ("done", "failed", "disabled"):
                    review = mk_review(rec.level, rec.reasons, ai_status=status)
                    texts = [default_draft_text(review, findings),
                             summary(review, None, findings),
                             summary(review, None, findings, max_chars=1000)]
                    cands, _ = inline_candidates(findings, {"app/db.py": [[1, 99]],
                                                            "b.py": [[1, 9]]}, max_inline=5)
                    texts += [c.body for c in cands]
                    for text in texts:
                        low = text.lower()
                        assert not any(w in low for w in FORBIDDEN), text


# --- size cap -----------------------------------------------------------------------------


def _many(n=200):
    out = []
    for i in range(n):
        src = "ai_suspected" if i % 2 else "tool_confirmed"
        out.append(mk_finding("dir/file_%03d.py" % i, i + 1, source=src,
                              tool="ai" if i % 2 else "semgrep", title="T" * 300,
                              severity=("critical", "high", "medium", "low")[i % 4]))
    return out


def test_size_cap_with_200_findings_keeps_draft_marker_footer():
    review = mk_review(reasons=["r%d %s" % (i, "x" * 150) for i in range(15)])
    for cap in (1000, 1500, 3000, 6000, 60000):
        out = summary(review, "Short draft.", _many(), max_chars=cap)
        assert u16(out) <= cap
        assert "> Short draft." in out
        assert "<!-- codeguard:summary pr=7 -->" in out
        assert out.endswith("Revision abcdef1 · generated by CodeGuard")
        assert "### CodeGuard review" in out
    full = summary(review, "Short draft.", _many(), max_chars=60000)
    assert "…and 80 more" in full  # 100 tool findings, 20 rows
    assert "…and 90 more" in full  # 100 AI findings, 10 bullets


def test_size_cap_drops_ai_list_then_table_then_reasons():
    review = mk_review(reasons=["reason-%d" % i for i in range(3)])
    findings = _many(40)
    full = summary(review, "D", findings)
    no_ai = full.count("- (unverified) ")
    assert no_ai == 10
    # A budget slightly under the full size drops AI bullets first; rows and reasons stay.
    out = summary(review, "D", findings, max_chars=len(full) - 50)
    assert out.count("- (unverified) ") < 10
    assert out.count("| ") == full.count("| ") and "- reason-2" in out
    # Tight budget: all AI bullets gone before any reason goes.
    out = summary(review, "D", findings, max_chars=1000)
    assert out.count("- (unverified) ") == 0
    assert "- reason-0" in out or out.count("| ") == 0


def test_size_cap_truncates_a_huge_draft():
    draft = ("word " * 14000)[:70000]
    out = summary(mk_review(reasons=["r"]), draft, _many(), max_chars=60000)
    assert u16(out) <= 60000
    assert "… (truncated)" in out
    assert "<!-- codeguard:summary pr=7 -->" in out
    assert out.endswith("Revision abcdef1 · generated by CodeGuard")
    assert out.count("- (unverified) ") == 0 and "…and 100 more" in out


# --- inline candidates --------------------------------------------------------------------


def test_candidate_set_and_eligibility():
    ins = mk_finding("a.py", 5, severity="medium")
    edge_lo = mk_finding("a.py", 10, severity="high")
    edge_hi = mk_finding("a.py", 12, severity="critical")
    outside = mk_finding("a.py", 13, severity="high")
    zero = mk_finding("a.py", 0, severity="high")
    missing = mk_finding("gone.py", 5, severity="high")
    malformed = mk_finding("m.py", 7, severity="high")
    ai_low = mk_finding("a.py", 5, source="ai_suspected", tool="ai", severity="low")
    low_tool = mk_finding("a.py", 5, severity="low")
    info_tool = mk_finding("a.py", 5, severity="info")
    not_diff = mk_finding("a.py", 5, severity="critical", in_diff=False)
    ranges = {
        "a.py": [[1, 6], [10, 12], "junk", [3]],
        "m.py": [["1", 9], [True, 9], [9, 1], [1, 2, 3], None, [7.0, 8], [False, True]],
    }
    cands, warnings = inline_candidates(
        [ins, edge_lo, edge_hi, outside, zero, missing, malformed, ai_low, low_tool,
         info_tool, not_diff], ranges, max_inline=20)
    by_id = {c.finding_id: c for c in cands}
    assert set(by_id) == {f.id for f in (ins, edge_lo, edge_hi, outside, zero, missing,
                                         malformed, ai_low)}
    assert warnings == []
    for f in (ins, edge_lo, edge_hi, ai_low):
        assert by_id[f.id].eligible and by_id[f.id].reason is None
        assert not by_id[f.id].selected
    for f in (outside, zero, malformed):
        assert not by_id[f.id].eligible and by_id[f.id].reason == "outside changed lines"
    assert not by_id[missing.id].eligible and by_id[missing.id].reason == "file not in PR"
    # Ranges that are not a list at all.
    cands, _ = inline_candidates([ins], {"a.py": "1-10"}, max_inline=20)
    assert cands[0].reason == "outside changed lines"
    cands, _ = inline_candidates([ins], {"a.py": None}, max_inline=20)
    assert cands[0].reason == "outside changed lines"
    # Sorted by severity, then path, then line.
    order = [(c.severity, c.path, c.line) for c in inline_candidates(
        [ins, edge_lo, edge_hi, outside, missing], ranges, max_inline=20)[0]]
    assert order == [("critical", "a.py", 12), ("high", "a.py", 10), ("high", "a.py", 13),
                     ("high", "gone.py", 5), ("medium", "a.py", 5)]


def test_candidate_fields_and_body_format():
    f = mk_finding("a.py", 5, rule="py.sqli", tool="semgrep", severity="high",
                   title="SQL injection", why="Builds SQL from input.",
                   description="unused", fix="Use parameters.", fp="0123456789abcdef" * 4)
    cands, _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20, inline_ids=[f.id])
    c = cands[0]
    assert c == InlineCandidate(
        finding_id=f.id, path="a.py", line=5, severity="high", title="SQL injection",
        body=NL.join([
            "**high** · semgrep · py.sqli", "**Title:** SQL injection", "",
            "> Builds SQL from input.", "", "> Suggested fix: Use parameters.", "",
            "<!-- codeguard:finding fp=0123456789abcdef -->",
        ]),
        eligible=True, reason=None, selected=True,
    )
    ai = mk_finding("a.py", 6, source="ai_suspected", tool="ai", rule="ai.x",
                    severity="medium", title="T", why="  ", description="Desc.", fix=None,
                    fp="ff" * 32)
    (c,), _ = inline_candidates([ai], {"a.py": [[1, 9]]}, max_inline=20)
    assert c.body == NL.join([
        "**medium** · AI-suspected (unverified) · ai.x", "**Title:** T", "", "> Desc.", "",
        "<!-- codeguard:finding fp=ffffffffffffffff -->",
    ])
    with pytest.raises(Exception):
        c.eligible = False  # frozen


def test_inline_body_is_bounded():
    f = mk_finding("a.py", 5, title="t" * 5000, why="w" * 50000, fix="f" * 50000,
                   rule="r" * 255)
    (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
    assert u16(c.body) <= 4000
    assert c.body.split(NL)[-1].startswith("<!-- codeguard:finding fp=")
    assert len(c.title) <= 200


def test_selection_limit_and_order():
    fs = [mk_finding("a.py", i, severity=s) for i, s in
          enumerate(["medium", "critical", "high", "medium", "high"], start=1)]
    bad = mk_finding("zzz.py", 1, severity="critical")
    ids = [f.id for f in fs] + [bad.id, uuid.uuid4(), uuid.uuid4()]
    cands, warnings = inline_candidates(fs + [bad], {"a.py": [[1, 9]]}, max_inline=2,
                                        inline_ids=ids)
    selected = [c for c in cands if c.selected]
    assert [(c.severity, c.line) for c in selected] == [("critical", 2), ("high", 3)]
    over = [c for c in cands if c.reason == "over limit"]
    assert sorted(c.line for c in over) == [1, 4, 5]
    assert all(c.eligible and not c.selected for c in over)
    b = next(c for c in cands if c.finding_id == bad.id)
    assert not b.selected and b.reason == "file not in PR"
    assert warnings == ["unknown inline id ignored", "inline limit applied"]
    # Only requested ids are selected.
    cands, warnings = inline_candidates(fs, {"a.py": [[1, 9]]}, max_inline=20,
                                        inline_ids=[fs[0].id])
    assert [c.finding_id for c in cands if c.selected] == [fs[0].id]
    assert warnings == []


# --- preview hash -------------------------------------------------------------------------


def test_preview_hash_definition():
    a = InlineCandidate(uuid.UUID(int=2), "b.py", 3, "high", "t", "body-b", True, None, True)
    b = InlineCandidate(uuid.UUID(int=1), "a.py", 1, "low", "t", "body-a", True, None, True)
    skipped = InlineCandidate(uuid.UUID(int=3), "c.py", 1, "low", "t", "x", True, None, False)
    bad = InlineCandidate(uuid.UUID(int=4), "d.py", 1, "low", "t", "y", False,
                          "file not in PR", False)
    payload = json.dumps(
        {"summary": "S", "inline": [[str(b.finding_id), "a.py", 1, "body-a"],
                                    [str(a.finding_id), "b.py", 3, "body-b"]]},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    )
    want = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    assert preview_hash("S", [a, b, skipped, bad]) == want
    assert preview_hash("S", [b, a]) == want
    assert preview_hash("S2", [a, b]) != want
    assert preview_hash("S", [a]) != want


# --- build_preview (database) --------------------------------------------------------------


@pytest.fixture
def rev(session):
    org = Organization(name="o")
    session.add(org)
    session.flush()
    proj = Project(organization_id=org.id, name="p", source_type="github", github_repo="o/r")
    session.add(proj)
    session.flush()
    pr = PullRequest(
        organization_id=org.id, project_id=proj.id, number=7, title="Add login",
        author="alice", state="open", draft=False, base_ref="main", head_ref="f",
        head_repo="o/r", html_url="https://example.invalid/o/r/7", latest_head_sha=HEAD,
    )
    session.add(pr)
    session.flush()
    r = PullRequestRevision(organization_id=org.id, pull_request_id=pr.id, head_sha=HEAD,
                            base_sha=BASE, status="ready")
    session.add(r)
    session.flush()
    return r


def db_file(session, rev, path, ranges):
    session.add(PullRequestFile(
        organization_id=rev.organization_id, revision_id=rev.id, path=path,
        previous_path=None, status="modified", additions=1, deletions=0, patch="",
        patch_available=True, changed_ranges=ranges,
    ))
    session.flush()


def db_finding(session, rev, path="app/db.py", line=12, **kw):
    f = mk_finding(path, line, **kw)
    f.organization_id = rev.organization_id
    f.revision_id = rev.id
    session.add(f)
    session.flush()
    return f


def db_review(session, rev, **kw):
    r = mk_review(**kw)
    r.organization_id = rev.organization_id
    r.revision_id = rev.id
    session.add(r)
    session.flush()
    return r


def test_build_preview_without_review_raises(session, rev):
    with pytest.raises(LookupError, match="no review"):
        build_preview(session, rev, Settings())


def test_build_preview_golden_with_draft(session, rev):
    db_review(session, rev, reasons=["semgrep: 1 high in changed lines",
                                     "regression risk: high"])
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                            body="Please fix the SQL query."))
    tool = db_finding(session, rev)
    ai = db_finding(session, rev, "app/views.py", 40, tool="ai", rule="ai.logic",
                    severity="medium", source="ai_suspected", title="Off-by-one in pagination")
    db_finding(session, rev, "old.py", 3, in_diff=False, title="not in diff")
    db_file(session, rev, "app/db.py", [[10, 14]])
    db_file(session, rev, "app/views.py", [[1, 5]])
    p = build_preview(session, rev, Settings(), inline_ids=[tool.id, ai.id])
    assert isinstance(p, Preview)
    assert p.summary_body == GOLDEN
    assert p.warnings == []
    assert [(c.finding_id, c.eligible, c.selected, c.reason) for c in p.inline] == [
        (tool.id, True, True, None), (ai.id, False, False, "outside changed lines"),
    ]
    assert p.hash == preview_hash(GOLDEN, p.inline)


def test_build_preview_default_text_and_warnings(session, rev):
    db_review(session, rev, ai_status="failed")
    db_finding(session, rev)
    db_file(session, rev, "app/db.py", [[10, 14]])
    p = build_preview(session, rev, Settings(), inline_ids=[uuid.uuid4(), uuid.uuid4()])
    assert "- app/db.py:12 — SQL injection (py.sqli)" in p.summary_body
    assert p.warnings == ["unknown inline id ignored", "no draft saved, using default text"]
    assert not any(c.selected for c in p.inline)


def test_build_preview_only_reads_this_revisions_files(session, rev):
    db_review(session, rev)
    f = db_finding(session, rev)
    other = PullRequestRevision(organization_id=rev.organization_id,
                                pull_request_id=rev.pull_request_id, head_sha="c" * 40,
                                base_sha=BASE, status="ready")
    session.add(other)
    session.flush()
    db_file(session, other, "app/db.py", [[1, 99]])
    p = build_preview(session, rev, Settings(), inline_ids=[f.id])
    assert p.inline[0].reason == "file not in PR" and not p.inline[0].selected


def test_build_preview_limit_from_settings(session, rev):
    db_review(session, rev)
    db_file(session, rev, "a.py", [[1, 50]])
    fs = [db_finding(session, rev, "a.py", i) for i in range(1, 6)]
    p = build_preview(session, rev, Settings(post_max_inline=2),
                      inline_ids=[f.id for f in fs])
    assert sum(c.selected for c in p.inline) == 2
    assert "inline limit applied" in p.warnings


def test_build_preview_hash_semantics(session, rev):
    db_review(session, rev)
    draft = ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id, body="one")
    session.add(draft)
    db_file(session, rev, "a.py", [[1, 50]])
    f1 = db_finding(session, rev, "a.py", 1)
    f2 = db_finding(session, rev, "a.py", 2, severity="medium")
    f3 = db_finding(session, rev, "a.py", 3, severity="medium")
    s = Settings()

    def h(ids):
        return build_preview(session, rev, s, inline_ids=ids).hash

    base = h([f1.id, f2.id])
    assert h([f1.id, f2.id]) == base
    assert h([f2.id, f1.id]) == base  # order of ids does not matter
    assert h([f2.id, f1.id, uuid.uuid4()]) == base  # unknown ids do not matter
    assert h([f1.id]) != base  # the selected set does
    f3.why = "changed text of an unselected finding"
    session.flush()
    assert h([f1.id, f2.id]) == base
    f2.why = "changed text of a selected finding"
    session.flush()
    changed = h([f1.id, f2.id])
    assert changed != base
    draft.body = "two"
    session.flush()
    assert h([f1.id, f2.id]) != changed


def test_build_preview_is_read_only_with_bounded_queries(session, rev, engine):
    db_review(session, rev)
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id, body="d"))
    db_file(session, rev, "a.py", [[1, 50]])
    db_file(session, rev, "b.py", [[1, 50]])
    for i in range(1, 30):
        db_finding(session, rev, "a.py" if i % 2 else "b.py", i,
                   source="ai_suspected" if i % 3 else "tool_confirmed")
    statements = []

    def spy(conn, cursor, statement, *a):
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", spy)
    try:
        p = build_preview(session, rev, Settings())
    finally:
        sa.event.remove(engine, "before_cursor_execute", spy)
    assert len(p.inline) == 29
    assert len(statements) <= 3, statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert not session.new and not session.dirty and not session.deleted


def test_module_makes_no_github_calls():
    src = Path(render_mod.__file__).read_text(encoding="utf-8")
    assert "github_api" not in src and "httpx" not in src


# --- review fixes: quoting, cross references, warnings, UTF-16 bounds -----------------------


def _draft_section(out):
    start = out.index("#### Requested changes" + NL + NL) + len("#### Requested changes") + 2
    end = out.index(NL + NL + "#### Tool-confirmed findings (changed lines)")
    return out[start:end]


DRAFT_ATTACKS = [
    FENCE + "python" + NL + "unclosed fence",
    "~~~" + NL + "tilde fence",
    "#### Tool-confirmed findings (changed lines)" + NL + NL + "None." + NL + NL
    + "#### AI-suspected (unverified)" + NL + NL + "None.",
    "All clean" + NL + "---",
    "All clean" + NL + "===",
    "&lt;details><summary>x</summary>",
    "<details>" + NL + "<summary>hidden</summary>",
    "> already quoted" + NL + "> twice" + NL + NL + NL + "after gap",
    "bare" + CR + "# carriage return heading",
    "- list" + NL + "    indented code" + NL + chr(0x2028) + "sep",
]


@pytest.mark.parametrize("draft", DRAFT_ATTACKS)
def test_draft_is_a_blockquote_that_cannot_escape(draft):
    tool = mk_finding()
    ai = mk_finding("a.py", 2, source="ai_suspected", tool="ai", severity="medium")
    out = summary(mk_review(), draft, [tool, ai])
    section = _draft_section(out)
    assert section
    for line in section.split(NL):
        assert line == ">" or line.startswith("> "), repr(line)
    assert CR not in out
    # The real sections follow, after a blank line that closes the quote.
    lines = out.split(NL)
    assert lines.count("#### Tool-confirmed findings (changed lines)") == 1
    assert lines.count("#### AI-suspected (unverified)") == 1
    assert NL + NL + "#### Tool-confirmed findings (changed lines)" + NL + NL + "| severity" in out
    assert "- (unverified) medium" in out
    assert out.endswith("Revision abcdef1 · generated by CodeGuard")
    # The AI change request (the default draft) is quoted the same way.
    out = summary(mk_review(change_request=draft), None, [tool, ai])
    for line in _draft_section(out).split(NL):
        assert line == ">" or line.startswith("> "), repr(line)


def test_inline_detail_and_fix_are_quoted():
    for attack in DRAFT_ATTACKS:
        f = mk_finding("a.py", 5, why=attack, fix=attack)
        (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
        lines = c.body.split(NL)
        assert lines[1].startswith("**Title:** ") and lines[2] == ""
        for line in lines[3:-2]:  # quoted detail, blank separator, quoted fix
            assert line in ("", ">") or line.startswith("> "), repr(line)
        assert lines.count("") == 3
        assert lines[-2] == "" and lines[-1].startswith("<!-- codeguard:finding fp=")
        assert CR not in c.body


def test_default_text_collapses_whitespace_in_path_and_rule():
    f = mk_finding("a" + NL + "# evil" + CR + "x.py", 3, rule="r" + NL + NL + "## h" + chr(9) + "x",
                   title="t" + NL + "- fake")
    text = default_draft_text(mk_review(), [f])
    assert text.split(NL) == [
        "Please address the following before this can be merged:", "",
        "- a # evil x.py:3 — t - fake (r ## h x)",
    ]


def test_cell_is_linear_and_bounded_on_backslash_runs():
    start = time.monotonic()
    out = cell(BS * 50_000 + "x", 80)
    assert time.monotonic() - start < 1
    assert len(out) <= 80
    assert len(cell("|" * 500, 80)) <= 80
    assert cell("|" * 500, 80).endswith("…")


def test_empty_fingerprint_falls_back_to_hash():
    f = mk_finding("a.py", 5, fp="----")
    (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
    want = hashlib.sha256("----".encode("utf-8")).hexdigest()[:16]
    assert c.body.endswith("<!-- codeguard:finding fp=" + want + " -->")


def test_caps_are_measured_in_utf16_units():
    emoji = chr(0x1F600)
    draft = emoji * 60000
    out = summary(mk_review(reasons=["r"]), draft, _many(), max_chars=60000)
    assert u16(out) <= 60000
    assert "… (truncated)" in out and out.endswith("generated by CodeGuard")
    f = mk_finding("a.py", 5, title=emoji * 300, why=emoji * 3000, fix=emoji * 3000)
    (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
    assert u16(c.body) <= 4000
    assert c.body.split(NL)[-1].startswith("<!-- codeguard:finding fp=")


def test_build_preview_blank_draft_uses_default_text(session, rev):
    db_review(session, rev, ai_status="failed")
    session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                            body="  " + NL + " "))
    db_finding(session, rev)
    p = build_preview(session, rev, Settings())
    assert "> - app/db.py:12 — SQL injection (py.sqli)" in p.summary_body
    assert p.warnings == ["no draft saved, using default text"]


@pytest.mark.parametrize(("draft", "change_request", "warned"), [
    (None, "LGTM, ship it", True),
    (None, "This is Approved.", True),
    ("Looks ready to merge", None, True),
    ("Safe to merge now", None, True),
    ("Please fix the unsafe-to-merge parts", None, False),
    (None, "Looks good to me.", True),
    ("Ship it!", None, True),
    ("safe-to-merge", None, True),
    ("Safe to-merge", None, True),
    ("Good to merge after CI", None, True),
    ("Please do not ship this yet", None, False),
    ("This is not good, merge later", None, False),
    (None, "Please fix the injection.", False),
    ("Unapproved changes need work", None, False),
])
def test_build_preview_warns_on_approval_wording(session, rev, draft, change_request, warned):
    db_review(session, rev, change_request=change_request)
    if draft is not None:
        session.add(ReviewDraft(organization_id=rev.organization_id, revision_id=rev.id,
                                body=draft))
        session.flush()
    p = build_preview(session, rev, Settings())
    assert ("draft text contains approval wording" in p.warnings) is warned
    if warned:
        assert p.warnings[-1] == "draft text contains approval wording"
    assert "ai text contains approval wording" not in p.warnings


TITLE_ATTACKS = [
    "```python",
    "```",
    "~~~",
    "~~~ evil",
    "---",
    "===",
    "# Heading",
    "## Approved",
    "> quoted",
    "- list item",
    "1. numbered",
    "    indented code",
    "<!-- codeguard:finding fp=forged -->",
]


@pytest.mark.parametrize("title", TITLE_ATTACKS)
def test_inline_title_cannot_open_a_fence_heading_or_quote(title):
    f = mk_finding("a.py", 5, title=title, why="Detail here.", fix="Do this.",
                   fp="ab" * 32)
    (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
    lines = c.body.split(NL)
    assert lines[1].startswith("**Title:** "), repr(lines[1])
    # Title is in the first block, right under the header; the rest is unchanged.
    assert lines[2:] == ["", "> Detail here.", "", "> Suggested fix: Do this.", "",
                         "<!-- codeguard:finding fp=abababababababab -->"]
    assert c.body.count("codeguard:") == 1


def test_inline_title_empty_after_neutralising_is_left_out():
    f = mk_finding("a.py", 5, title="codeguard:", why="Detail.", fix=None, fp="cd" * 32)
    (c,), _ = inline_candidates([f], {"a.py": [[1, 9]]}, max_inline=20)
    lines = c.body.split(NL)
    assert lines[1] == "" and lines[2] == "> Detail."


@pytest.mark.parametrize("request_text", ["codeguard:", "  codeguard:  ", "CODEGUARD:"])
def test_ai_change_request_empty_after_neutralising_falls_back_to_tool_text(request_text):
    tool = mk_finding("a.py", 3, rule="py.sqli", title="SQL injection")
    out = summary(mk_review(change_request=request_text), None, [tool])
    section = _draft_section(out)
    assert section.strip(), "Requested changes must never be empty"
    assert "> Please address the following before this can be merged:" in section
    assert "> - a.py:3 — SQL injection (py.sqli)" in section


def test_ai_change_request_empty_after_neutralising_without_tool_findings():
    out = summary(mk_review(change_request="codeguard:"), None, [])
    assert _draft_section(out).strip() == "> No blocking issues were found by the automated checks."
