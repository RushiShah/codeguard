"""Task 3 (Plan 3B): starter standards packs (data only).

Every rule must pass Task 1's validation, executable bodies must render to canonical
Semgrep YAML, and no text may contain words that read as an all-clear in review output.
The rules' behaviour against real Semgrep is checked live (opt-in) in Task 5.
"""

import dataclasses
import re

import pytest

from app.standards import packs as P
from app.standards.packs import PACKS, Pack, PackRule, get_pack, pack_summaries
from app.standards.rules import (
    ECOSYSTEMS,
    GUIDANCE_MAX,
    KEY_RE,
    KINDS,
    SEVERITIES,
    TITLE_MAX,
    WHY_MAX,
    build_semgrep_yaml,
    validate_rendered,
    validate_rule_fields,
    validate_semgrep_rule,
)

PACK_IDS = ("python-core", "js_ts-core", "php-core", "dart-core")
ECO_LANGS = {
    "python": {"python"},
    "js_ts": {"javascript", "typescript"},
    "php": {"php"},
    "dart": {"dart"},
}
BANNED = re.compile("safe|approved|lgtm", re.IGNORECASE)
SAMPLE_MAX = 2000

ALL_RULES = [(pack, rule) for pack in PACKS.values() for rule in pack.rules]
EXECUTABLE = [(p, r) for p, r in ALL_RULES if r.kind == "executable"]
GUIDANCE = [(p, r) for p, r in ALL_RULES if r.kind == "guidance"]


def rid(item) -> str:
    pack, rule = item
    return f"{pack.id}:{rule.key}"


def validated(pack: Pack, rule: PackRule):
    return validate_rule_fields(
        key=rule.key,
        title=rule.title,
        kind=rule.kind,
        ecosystem=pack.ecosystem,
        severity=rule.severity,
        guidance=rule.guidance,
        semgrep_yaml=rule.semgrep_yaml,
    )


# ---------------------------------------------------------------- packs


def test_pack_ids_and_ecosystems():
    assert tuple(PACKS) == PACK_IDS
    assert {p.id: p.ecosystem for p in PACKS.values()} == {
        "python-core": "python",
        "js_ts-core": "js_ts",
        "php-core": "php",
        "dart-core": "dart",
    }
    for pack_id, pack in PACKS.items():
        assert isinstance(pack, Pack)
        assert pack.id == pack_id
        assert pack.ecosystem in ECOSYSTEMS
        assert pack.title.strip() and len(pack.title) <= TITLE_MAX
        assert pack.description.strip() and len(pack.description) <= GUIDANCE_MAX
        assert isinstance(pack.rules, tuple)
        assert all(isinstance(r, PackRule) for r in pack.rules)


@pytest.mark.parametrize("pack_id", PACK_IDS)
def test_rule_counts_and_kind_mix(pack_id):
    pack = PACKS[pack_id]
    assert 4 <= len(pack.rules) <= 10
    kinds = [r.kind for r in pack.rules]
    assert kinds.count("executable") >= (1 if pack.ecosystem == "dart" else 2)
    assert kinds.count("guidance") >= 2


def test_keys_unique_within_and_across_packs():
    keys = [r.key for _, r in ALL_RULES]
    assert len(keys) == len(set(keys))
    for pack in PACKS.values():
        pk = [r.key for r in pack.rules]
        assert len(pk) == len(set(pk))


def test_dataclasses_are_frozen():
    pack = PACKS["python-core"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pack.title = "x"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pack.rules[0].severity = "critical"  # type: ignore[misc]
    assert [f.name for f in dataclasses.fields(Pack)] == [
        "id", "ecosystem", "title", "description", "rules",
    ]
    assert [f.name for f in dataclasses.fields(PackRule)] == [
        "key", "title", "kind", "severity", "guidance", "semgrep_yaml",
        "sample_bad", "sample_good",
    ]


def test_packs_mapping_is_read_only():
    with pytest.raises(TypeError):
        PACKS["x"] = PACKS["python-core"]  # type: ignore[index]
    with pytest.raises(TypeError):
        del PACKS["python-core"]  # type: ignore[attr-defined]
    assert tuple(PACKS) == PACK_IDS


# ---------------------------------------------------------------- rules


@pytest.mark.parametrize("item", ALL_RULES, ids=rid)
def test_every_rule_passes_validation(item):
    pack, rule = item
    v = validated(pack, rule)
    assert KEY_RE.fullmatch(rule.key)
    assert rule.kind in KINDS
    assert rule.severity in SEVERITIES
    assert rule.severity != "critical"
    assert v.title == rule.title
    assert v.guidance == rule.guidance


@pytest.mark.parametrize("item", EXECUTABLE, ids=rid)
def test_executable_rule_renders_canonical_yaml(item):
    pack, rule = item
    v = validated(pack, rule)
    text = build_semgrep_yaml(v)
    validate_rendered(text)
    assert '"id": "standards.' + rule.key + '"' in text
    assert len(rule.guidance or "") <= WHY_MAX and rule.guidance


@pytest.mark.parametrize("item", EXECUTABLE, ids=rid)
def test_executable_languages_match_ecosystem(item):
    pack, rule = item
    body = validate_semgrep_rule(rule.semgrep_yaml)
    assert set(body["languages"]) <= ECO_LANGS[pack.ecosystem]


@pytest.mark.parametrize("item", EXECUTABLE, ids=rid)
def test_executable_samples(item):
    _, rule = item
    for sample in (rule.sample_bad, rule.sample_good):
        assert isinstance(sample, str)
        assert sample.strip()
        assert len(sample) <= SAMPLE_MAX
    assert rule.sample_bad != rule.sample_good


@pytest.mark.parametrize("item", GUIDANCE, ids=rid)
def test_guidance_rules_have_text_and_no_semgrep(item):
    _, rule = item
    assert isinstance(rule.guidance, str) and rule.guidance.strip()
    assert len(rule.guidance) <= GUIDANCE_MAX
    assert rule.semgrep_yaml is None
    assert rule.sample_bad is None and rule.sample_good is None


@pytest.mark.parametrize("item", EXECUTABLE, ids=rid)
def test_executable_rules_have_a_semgrep_body(item):
    _, rule = item
    assert isinstance(rule.semgrep_yaml, str) and rule.semgrep_yaml.strip()


@pytest.mark.parametrize("item", ALL_RULES, ids=rid)
def test_no_banned_words_in_rule_text(item):
    _, rule = item
    for value in dataclasses.astuple(rule):
        if isinstance(value, str):
            assert not BANNED.search(value), value


@pytest.mark.parametrize("pack_id", PACK_IDS)
def test_no_banned_words_in_pack_text(pack_id):
    pack = PACKS[pack_id]
    for value in (pack.id, pack.title, pack.description):
        assert not BANNED.search(value), value


def test_banned_word_check_catches_case_variants():
    assert BANNED.search("This is SAFE") and BANNED.search("lgtm") and BANNED.search("Approved")


# ---------------------------------------------------------------- fix round 1 shapes


def rule(key: str) -> PackRule:
    (found,) = [r for _, r in ALL_RULES if r.key == key]
    return found


# Every shape a rule must match appears in sample_bad and every near-miss in sample_good
# (the live run in Task 5 checks each try/comparison line is matched / not matched).
SHAPES = {
    "no-bare-except": (
        ["    except:\n        return None\n\n", "    except OSError:\n        return None\n    except:",
         "    except:\n        data = None\n    else:\n        data = data.strip()\n    return",
         "    except:\n        return None\n    finally:",
         "    except:\n        data = None\n    else:\n        data = data.strip()\n    finally:"],
        ["    except OSError:", "    except Exception:\n        return None\n    finally:",
         "    except (ValueError, KeyError):\n        data = None\n    else:",
         "        return handle.read()\n    finally:"],
    ),
    "no-empty-catch": (
        ["  } catch (err) {\n  }\n  return", "  } catch {\n  }\n  return",
         "  } catch (err) {\n  } finally {", "  } catch {\n  } finally {",
         "  } catch (err) {\n    // ignore\n  }"],
        ["  } catch (err) {\n    logger.warn", "  } catch {\n    logger.warn(\"invalid JSON\");\n  } finally {",
         "    return JSON.parse(text);\n  } finally {"],
    ),
    "dart-no-empty-catch": (
        ["  } catch (e) {\n  }\n  return", "  } catch (e, st) {\n  }",
         "  } on FormatException catch (e) {\n  }", "  } on FormatException catch (e, st) {\n  }",
         "  } on FormatException {\n  }", "  } catch (e) {\n  } finally {",
         "  } catch (e) {\n    // ignore\n  }"],
        ["  } catch (e, st) {\n    log.warning", "  } on FormatException {\n    log.warning",
         "    return int.parse(text);\n  } finally {"],
    ),
    "no-double-equals": (
        ["value == 0;", "value != '';", "value == undefined;"],
        ["value === 0;", "value !== '';", "value == null;", "value != null;", "null == value;",
         "null != value;"],
    ),
}


@pytest.mark.parametrize("key", sorted(SHAPES))
def test_samples_cover_every_shape(key):
    r = rule(key)
    bad, good = SHAPES[key]
    for shape in bad:
        assert shape in r.sample_bad, shape
    for shape in good:
        assert shape in r.sample_good, shape


def test_empty_catch_rules_are_low_and_explain_comment_only_handlers():
    for key in ("no-empty-catch", "dart-no-empty-catch"):
        r = rule(key)
        assert r.severity == "low"
        assert "only a comment is still flagged" in r.guidance


def test_try_rules_cover_finally_and_else_tails():
    bare = validate_semgrep_rule(rule("no-bare-except").semgrep_yaml)["pattern-either"]
    assert len(bare) == 4
    tails = [p["pattern"] for p in bare]
    assert sum("else:" in t for t in tails) == 2 and sum("finally:" in t for t in tails) == 2
    js = [p["pattern"] for p in validate_semgrep_rule(rule("no-empty-catch").semgrep_yaml)["pattern-either"]]
    assert sum("finally" in t for t in js) == 2 and len(js) == 4
    dart = [
        p["pattern"]
        for p in validate_semgrep_rule(rule("dart-no-empty-catch").semgrep_yaml)["pattern-either"]
    ]
    assert len(dart) == 10 and sum("finally" in t for t in dart) == 5
    assert any("catch ($ERR, $STACK)" in t for t in dart)
    assert any("on $TYPE {" in t for t in dart)


def test_double_equals_allows_reversed_null():
    body = validate_semgrep_rule(rule("no-double-equals").semgrep_yaml)["patterns"]
    nots = {p["pattern-not"] for p in body if "pattern-not" in p}
    assert nots == {"$A == null", "$A != null", "null == $B", "null != $B"}


# ---------------------------------------------------------------- lookup / summaries


def test_get_pack():
    for pack_id in PACK_IDS:
        assert get_pack(pack_id) is PACKS[pack_id]
    assert get_pack("nope") is None
    assert get_pack("") is None
    assert get_pack("PYTHON-CORE") is None


@pytest.mark.parametrize("bad", [None, 1, b"python-core", ["python-core"], {"a": 1}])
def test_get_pack_rejects_non_str(bad):
    assert get_pack(bad) is None  # type: ignore[arg-type]


def test_pack_summaries_shape_and_counts():
    summaries = pack_summaries()
    assert isinstance(summaries, list)
    assert [s["id"] for s in summaries] == list(PACK_IDS)
    for s in summaries:
        assert set(s) == {
            "id", "ecosystem", "title", "description", "rule_count", "executable_count",
        }
        pack = PACKS[s["id"]]
        assert s["ecosystem"] == pack.ecosystem
        assert s["title"] == pack.title
        assert s["description"] == pack.description
        assert s["rule_count"] == len(pack.rules)
        assert s["executable_count"] == sum(r.kind == "executable" for r in pack.rules)


def test_pack_summaries_returns_fresh_lists():
    a = pack_summaries()
    a[0]["rule_count"] = -1
    a.clear()
    assert pack_summaries()[0]["rule_count"] == len(PACKS["python-core"].rules)


def test_module_exports():
    assert set(P.__all__) >= {"PACKS", "Pack", "PackRule", "get_pack", "pack_summaries"}
