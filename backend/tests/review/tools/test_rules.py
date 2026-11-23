from pathlib import Path

import pytest
import yaml

RULES_DIR = Path(__file__).resolve().parents[3] / "rules" / "semgrep"
REQUIRED_IDS = {
    "codeguard.python.eval-exec",
    "codeguard.python.subprocess-shell-true",
    "codeguard.python.sql-string-format",
    "codeguard.python.yaml-unsafe-load",
    "codeguard.python.pickle-loads",
    "codeguard.javascript.eval",
    "codeguard.javascript.innerhtml-assignment",
    "codeguard.javascript.child-process-exec-concat",
    "codeguard.php.eval",
    "codeguard.php.unserialize-user-input",
    "codeguard.php.sql-concat-superglobal",
    "codeguard.php.shell-exec-superglobal",
}
PATTERN_KEYS = {"pattern", "patterns", "pattern-either", "pattern-regex"}


def _files() -> list[Path]:
    return sorted(RULES_DIR.glob("*.yml"))


def _rules() -> list[dict]:
    rules: list[dict] = []
    for path in _files():
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict) and isinstance(data.get("rules"), list), path
        rules.extend(data["rules"])
    return rules


def test_rule_files_present():
    assert [p.name for p in _files()] == ["javascript.yml", "php.yml", "python.yml"]


def test_no_other_rule_files_in_rules_tree():
    # semgrep loads every YAML under --config /rules; only the pack belongs there.
    tree = RULES_DIR.parent
    yamls = sorted(
        p.relative_to(tree).as_posix()
        for p in tree.rglob("*")
        if p.suffix in (".yml", ".yaml", ".json")
    )
    assert yamls == ["semgrep/javascript.yml", "semgrep/php.yml", "semgrep/python.yml"]


def test_required_ids_present_exactly_once():
    ids = [r.get("id") for r in _rules()]
    for rule_id in REQUIRED_IDS:
        assert ids.count(rule_id) == 1, rule_id
    assert len(ids) == len(set(ids))


def test_rule_count_is_small_pack():
    assert 8 <= len(_rules()) <= 12


def test_ids_prefixed_and_match_file_language():
    for path in _files():
        lang = path.stem
        for rule in yaml.safe_load(path.read_text(encoding="utf-8"))["rules"]:
            assert rule["id"].startswith(f"codeguard.{lang}."), rule["id"]


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: r.get("id", "?"))
def test_rule_fields(rule):
    assert isinstance(rule.get("id"), str) and rule["id"]
    assert isinstance(rule.get("message"), str) and rule["message"].strip()
    assert rule.get("severity") in {"ERROR", "WARNING", "INFO"}
    langs = rule.get("languages")
    assert isinstance(langs, list) and langs
    assert all(isinstance(lang, str) and lang for lang in langs)
    assert len(PATTERN_KEYS & set(rule)) == 1

    meta = rule.get("metadata")
    assert isinstance(meta, dict)
    for key in ("severity", "confidence", "why", "fix", "category"):
        assert isinstance(meta.get(key), str) and meta[key].strip(), key
    assert meta["severity"] in {"critical", "high", "medium", "low", "info"}
    assert meta["confidence"] in {"high", "medium", "low"}
