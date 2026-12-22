"""Owner standard rules: field validation and canonical Semgrep YAML.

This module is the security boundary for owner-pasted Semgrep rules. Those rules later run
inside the tool sandbox against untrusted repositories, so the owner's text is never
written through: it is parsed defensively, checked against a small allow-list, and the
rule file Semgrep reads is rebuilt by us (``build_semgrep_yaml``) and checked a second
time (``validate_rendered``) before it is mounted.

YAML handling (two phases, no constructor other than PyYAML's safe one):

1. ``yaml.compose`` with ``_GuardLoader`` (a ``yaml.SafeLoader`` subclass) builds only the
   node graph, constructing no Python objects. ``compose_node`` refuses every alias and
   every anchor, caps the number of nodes and the nesting depth (so "billion laughs" style
   growth and deep-nesting recursion are impossible), and the node walk refuses any tag
   outside the YAML core schema (map, seq, str, int, float, bool, null). That rejects
   ``!!python/...``, ``!!binary``, ``!!set``, ``!!omap``, timestamps, merge keys
   (``<<``), local ``!tags`` and ``%TAG`` handles. Mapping keys must be plain strings and
   may not repeat (duplicate keys are otherwise silently last-wins in PyYAML).
2. Only then ``yaml.safe_load`` constructs the (already vetted) document.

``RuleError`` carries a fixed message per code and is never chained to the underlying
error, so no owner-supplied text (which may be hostile or contain secrets) reaches an
error message, log line or traceback.
"""

from __future__ import annotations

import re
import unicodedata
import warnings
from dataclasses import dataclass

import yaml

SEVERITIES = ("critical", "high", "medium", "low", "info")
ECOSYSTEMS = ("python", "js_ts", "php", "dart")
KINDS = ("executable", "guidance")
KEY_RE = re.compile("^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$")

TITLE_MAX = 120
GUIDANCE_MAX = 1500
WHY_MAX = 500
# AI-drafted suggestions keep their one-line evidence after this separator in ``guidance``;
# the review strips it again before the guidance reaches a prompt.
SUGGESTION_EVIDENCE_SEPARATOR = "\n\nEvidence: "
SEMGREP_YAML_MAX = 8000

# Semgrep language names accepted in ``languages``. ``dart`` stays until Task 5's live
# check decides whether Semgrep 1.99 supports it.
LANGUAGES = ("python", "javascript", "typescript", "php", "dart")
SEMGREP_SEVERITY = {
    "critical": "ERROR",
    "high": "ERROR",
    "medium": "WARNING",
    "low": "INFO",
    "info": "INFO",
}
ID_PREFIX = "standards."

PATTERN_MAX = 2000
REGEX_MAX = 300
DEPTH_MAX = 4  # pattern-operator nesting (the top-level operator is level 1)
ENTRIES_MAX = 20  # items across every patterns / pattern-either list
NODE_MAX = 400  # YAML nodes in an owner rule
YAML_DEPTH_MAX = 32  # YAML collection nesting
RENDERED_MAX = 131072  # canonical file: non-ASCII is escaped (up to 10 chars per char)
RENDERED_NODE_MAX = NODE_MAX + 32  # the canonical wrapper adds about 21 nodes

MESSAGES = {
    "bad_key": "Rule key must be 3-64 characters of a-z, 0-9, '.', '_' or '-', starting and ending with a letter or digit.",
    "bad_title": "Rule title must be 1-120 characters on one line without control characters.",
    "bad_kind": "Rule kind must be executable or guidance.",
    "bad_severity": "Rule severity must be one of critical, high, medium, low, info.",
    "bad_ecosystem": "Rule ecosystem must be one of python, js_ts, php, dart.",
    "bad_guidance": "Rule guidance text is missing, too long or contains control characters.",
    "bad_yaml": "Semgrep rule is not valid plain YAML (anchors, aliases, tags and duplicate keys are not allowed).",
    "forbidden_key": "Semgrep rule uses a key that is not allowed.",
    "too_large": "Semgrep rule is too large.",
    "bad_pattern": "Semgrep rule patterns are missing, malformed, too long, too many or nested too deeply.",
    "bad_regex": "Semgrep rule regex is invalid, too long or likely to be catastrophically slow.",
    "bad_language": "Semgrep rule languages must be a non-empty list of python, javascript, typescript, php, dart.",
    "title_placeholder": "Executable rule titles may not contain Semgrep placeholders such as $NAME.",
}


class RuleError(ValueError):
    """Validation failure with a fixed ``code`` and a fixed message (never the input)."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES[code])
        self.code = code
        self.__cause__ = None
        self.__suppress_context__ = True


@dataclass(frozen=True)
class ValidatedRule:
    key: str
    title: str
    kind: str
    ecosystem: str
    severity: str
    guidance: str | None
    semgrep_body: dict | None


# ---------------------------------------------------------------- text fields

_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_NL = chr(10)
_TAB = chr(9)
_CRLF = chr(13) + chr(10)


def _has_bad_char(text: str, *, allow_newline_tab: bool) -> bool:
    for ch in text:
        if allow_newline_tab and ch in (_NL, _TAB):
            continue
        if unicodedata.category(ch) in _BAD_CATEGORIES:
            return True
    return False


def _key_ok(key: object) -> bool:
    return isinstance(key, str) and KEY_RE.fullmatch(key) is not None and ".." not in key


def _check_key(key: object) -> str:
    if not _key_ok(key):
        raise RuleError("bad_key")
    return key  # type: ignore[return-value]


def validate_severity(severity: object) -> str:
    """Check a severity on its own (PATCH / override); raises ``RuleError('bad_severity')``."""
    if not isinstance(severity, str) or severity not in SEVERITIES:
        raise RuleError("bad_severity")
    return severity


def _check_title(title: object) -> str:
    if not isinstance(title, str) or _has_bad_char(title, allow_newline_tab=False):
        raise RuleError("bad_title")
    title = title.strip()
    if not title or len(title) > TITLE_MAX:
        raise RuleError("bad_title")
    return title


# Semgrep substitutes metavariables ($X, $...ARGS, regex groups $1) in a rule's ``message``
# with text from the scanned code. An executable rule's title becomes that message, so a
# placeholder there would let repository content into the finding title.
_PLACEHOLDER_RE = re.compile("[$]([.][.][.])?[A-Za-z0-9_]")


def _check_message_title(title: object) -> str:
    title = _check_title(title)
    if _PLACEHOLDER_RE.search(title) is not None:
        raise RuleError("title_placeholder")
    return title


def _check_guidance(text: object, limit: int) -> str:
    """Multi-line owner text: CRLF normalised, \\n and \\t allowed, stripped, bounded."""
    if not isinstance(text, str):
        raise RuleError("bad_guidance")
    text = text.replace(_CRLF, _NL)
    if _has_bad_char(text, allow_newline_tab=True):
        raise RuleError("bad_guidance")
    text = text.strip()
    if not text or len(text) > limit:
        raise RuleError("bad_guidance")
    return text


def _absent(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


# ---------------------------------------------------------------- YAML parsing

_CORE_TAGS = frozenset(
    "tag:yaml.org,2002:" + t for t in ("map", "seq", "str", "int", "float", "bool", "null")
)
_STR_TAG = "tag:yaml.org,2002:str"


class _Unsafe(Exception):
    """Raised inside the composer; converted to ``RuleError('bad_yaml')``."""


class _GuardLoader(yaml.SafeLoader):
    """Composer that refuses aliases and anchors and bounds node count and nesting."""

    node_max = NODE_MAX

    def __init__(self, stream) -> None:
        super().__init__(stream)
        self._guard_nodes = 0
        self._guard_depth = 0

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise _Unsafe()
        if getattr(self.peek_event(), "anchor", None) is not None:
            raise _Unsafe()
        self._guard_nodes += 1
        if self._guard_nodes > self.node_max:
            raise _Unsafe()
        self._guard_depth += 1
        if self._guard_depth > YAML_DEPTH_MAX:
            raise _Unsafe()
        try:
            return super().compose_node(parent, index)
        finally:
            self._guard_depth -= 1


class _RenderedGuardLoader(_GuardLoader):
    node_max = RENDERED_NODE_MAX


def _check_nodes(root: yaml.Node) -> None:
    stack = [root]
    while stack:
        node = stack.pop()
        if node.tag not in _CORE_TAGS:
            raise _Unsafe()
        if isinstance(node, yaml.MappingNode):
            seen: set[str] = set()
            for key_node, value_node in node.value:
                if not isinstance(key_node, yaml.ScalarNode) or key_node.tag != _STR_TAG:
                    raise _Unsafe()
                if key_node.value in seen:
                    raise _Unsafe()
                seen.add(key_node.value)
                stack.append(value_node)
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)


_FAILED = object()


def _parse(text: object, *, max_len: int, loader: type[_GuardLoader]) -> object:
    if not isinstance(text, str):
        raise RuleError("bad_yaml")
    if len(text) > max_len:
        raise RuleError("too_large")
    if chr(0) in text:
        raise RuleError("bad_yaml")
    result: object = _FAILED
    try:
        root = yaml.compose(text, Loader=loader)
        if root is not None:
            _check_nodes(root)
            result = yaml.safe_load(text)
    except (_Unsafe, yaml.YAMLError, RecursionError, ValueError, TypeError, OverflowError):
        result = _FAILED
    # Raised outside the except block so no parser error (which quotes input) is chained.
    if result is _FAILED:
        raise RuleError("bad_yaml")
    return result


# ---------------------------------------------------------------- regexes

_BRACE_RE = re.compile("[{]([0-9]*)(,?)([0-9]*)[}]")
_METAVAR_RE = re.compile("^[$][A-Z_][A-Z0-9_]*$")


def _skip_class(rx: str, i: int) -> int:
    """Index just past the character class that starts at ``rx[i] == '['``."""
    n = len(rx)
    j = i + 1
    if j < n and rx[j] == "^":
        j += 1
    if j < n and rx[j] == "]":
        j += 1
    while j < n and rx[j] != "]":
        j += 2 if rx[j] == chr(92) else 1
    return j + 1


def _catastrophic(rx: str) -> bool:
    """Conservative heuristic, not a proof: a quantified group whose body itself holds an
    unbounded quantifier (``+``, ``*`` or ``{n,}``), e.g. ``(a+)+``, ``(.*)*``, ``(x+){2,}``.

    Escapes and character classes are skipped. Overlapping alternation such as ``(a|aa)+``
    is not detected; Semgrep's per-rule timeout and the tool timeout remain the backstop.
    """
    n = len(rx)
    opens: list[int] = []
    groups: list[tuple[int, int]] = []
    unbounded: list[int] = []
    i = 0
    while i < n:
        c = rx[i]
        if c == chr(92):
            i += 2
            continue
        if c == "[":
            i = _skip_class(rx, i)
            continue
        if c == "(":
            opens.append(i)
        elif c == ")":
            if opens:
                groups.append((opens.pop(), i))
        elif c in "*+":
            unbounded.append(i)
        elif c == "{":
            m = _BRACE_RE.match(rx, i)
            if m and m.group(2) == "," and m.group(3) == "":
                unbounded.append(i)
        i += 1
    for start, end in groups:
        nxt = end + 1
        if nxt >= n:
            continue
        quantified = rx[nxt] in "*+" or (rx[nxt] == "{" and _BRACE_RE.match(rx, nxt) is not None)
        if quantified and any(start < u < end for u in unbounded):
            return True
    return False


def _check_regex(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > REGEX_MAX
        or _has_bad_char(value, allow_newline_tab=False)
    ):
        raise RuleError("bad_regex")
    ok = True
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        try:
            re.compile(value)
        except (re.error, Warning, RecursionError, OverflowError, ValueError):
            ok = False
    if not ok or _catastrophic(value):
        raise RuleError("bad_regex")
    return value


# ---------------------------------------------------------------- Semgrep body

_TOP_OPS = ("pattern", "patterns", "pattern-either", "pattern-regex")
_TOP_KEYS = frozenset(("languages",) + _TOP_OPS)
_STRING_OPS = frozenset({"pattern", "pattern-not", "pattern-inside", "pattern-not-inside"})
# The allow-list inside patterns / pattern-either, plus the two list operators themselves
# (nesting is bounded by DEPTH_MAX).
_INNER_KEYS = frozenset(
    _STRING_OPS
    | {"pattern-regex", "metavariable-regex", "focus-metavariable", "patterns", "pattern-either"}
)
# Semgrep accepts these only directly inside ``patterns`` (not in ``pattern-either``).
_PATTERNS_ONLY = frozenset(
    {"pattern-not", "pattern-not-inside", "metavariable-regex", "focus-metavariable"}
)
# ``patterns`` needs at least one positive term.
_POSITIVE = frozenset({"pattern", "pattern-regex", "patterns", "pattern-either", "pattern-inside"})
_MV_KEYS = frozenset({"metavariable", "regex"})


def _check_pattern_str(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > PATTERN_MAX
        or _has_bad_char(value, allow_newline_tab=True)
    ):
        raise RuleError("bad_pattern")
    return value


def _check_metavar(value: object) -> str:
    if not isinstance(value, str) or _METAVAR_RE.fullmatch(value) is None:
        raise RuleError("bad_pattern")
    return value


def _check_operator(key: str, value: object, level: int, counter: list[int]) -> object:
    if level > DEPTH_MAX:
        raise RuleError("bad_pattern")
    if key in _STRING_OPS:
        return _check_pattern_str(value)
    if key == "pattern-regex":
        return _check_regex(value)
    if key == "metavariable-regex":
        if not isinstance(value, dict):
            raise RuleError("bad_pattern")
        if any(k not in _MV_KEYS for k in value):
            raise RuleError("forbidden_key")
        if set(value) != _MV_KEYS:
            raise RuleError("bad_pattern")
        return {"metavariable": _check_metavar(value["metavariable"]), "regex": _check_regex(value["regex"])}
    if key == "focus-metavariable":
        if isinstance(value, list):
            if not value:
                raise RuleError("bad_pattern")
            return [_check_metavar(v) for v in value]
        return _check_metavar(value)
    # patterns / pattern-either
    if not isinstance(value, list) or not value:
        raise RuleError("bad_pattern")
    out: list[dict] = []
    for item in value:
        counter[0] += 1
        if counter[0] > ENTRIES_MAX:
            raise RuleError("bad_pattern")
        if not isinstance(item, dict):
            raise RuleError("bad_pattern")
        if any(not isinstance(k, str) or k not in _INNER_KEYS for k in item):
            raise RuleError("forbidden_key")
        if len(item) != 1:
            raise RuleError("bad_pattern")
        ((inner_key, inner_value),) = item.items()
        if key == "pattern-either" and inner_key in _PATTERNS_ONLY:
            raise RuleError("bad_pattern")
        out.append({inner_key: _check_operator(inner_key, inner_value, level + 1, counter)})
    if key == "patterns" and not any(next(iter(i)) in _POSITIVE for i in out):
        raise RuleError("bad_pattern")
    return out


def _check_languages(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(v, str) or v not in LANGUAGES for v in value)
        or len(set(value)) != len(value)
    ):
        raise RuleError("bad_language")
    return list(value)


def _check_body(body: object) -> dict:
    """Validate a rule body mapping and return a freshly built plain copy."""
    if not isinstance(body, dict):
        raise RuleError("bad_yaml")
    if any(not isinstance(k, str) or k not in _TOP_KEYS for k in body):
        raise RuleError("forbidden_key")
    if "languages" not in body:
        raise RuleError("bad_language")
    languages = _check_languages(body["languages"])
    ops = [k for k in _TOP_OPS if k in body]
    if len(ops) != 1:
        raise RuleError("bad_pattern")
    op = ops[0]
    return {"languages": languages, op: _check_operator(op, body[op], 1, [0])}


def validate_semgrep_rule(text: str) -> dict:
    """Validate an owner-pasted Semgrep rule body (``languages`` plus one pattern operator).

    ``id``, ``message``, ``severity``, ``metadata`` and every key outside the allow-list
    are rejected with ``forbidden_key``; we supply those ourselves when rendering.
    """
    data = _parse(text, max_len=SEMGREP_YAML_MAX, loader=_GuardLoader)
    return _check_body(data)


def validate_rule_fields(
    *,
    key: str,
    title: str,
    kind: str,
    ecosystem: str,
    severity: str,
    guidance: str | None,
    semgrep_yaml: str | None,
) -> ValidatedRule:
    key = _check_key(key)
    title = _check_title(title)
    if not isinstance(kind, str) or kind not in KINDS:
        raise RuleError("bad_kind")
    if not isinstance(ecosystem, str) or ecosystem not in ECOSYSTEMS:
        raise RuleError("bad_ecosystem")
    if not isinstance(severity, str) or severity not in SEVERITIES:
        raise RuleError("bad_severity")
    if kind == "guidance":
        text = _check_guidance(guidance, GUIDANCE_MAX)
        if not _absent(semgrep_yaml):
            raise RuleError("bad_yaml")
        return ValidatedRule(key, title, kind, ecosystem, severity, text, None)
    title = _check_message_title(title)
    why = None if _absent(guidance) else _check_guidance(guidance, WHY_MAX)
    if not isinstance(semgrep_yaml, str):
        raise RuleError("bad_yaml")
    body = validate_semgrep_rule(semgrep_yaml)
    return ValidatedRule(key, title, kind, ecosystem, severity, why, body)


# ---------------------------------------------------------------- canonical rendering

_RULE_REQUIRED = ("id", "message", "severity", "metadata")
_RENDERED_KEYS = frozenset(_RULE_REQUIRED) | _TOP_KEYS
_META_KEYS = frozenset({"severity", "confidence", "why", "category", "fix"})
_SEMGREP_LEVELS = ("ERROR", "WARNING", "INFO")


def build_semgrep_yaml(rule: ValidatedRule) -> str:
    """Render the canonical single-rule Semgrep file for an executable rule.

    Everything except the validated body is forced by us; the output is deterministic
    (sorted keys, block style, ASCII only) and is re-checked with ``validate_rendered``.
    """
    if rule.kind != "executable" or rule.semgrep_body is None:
        raise ValueError("only executable rules with a Semgrep body can be rendered")
    body = _check_body(rule.semgrep_body)
    if not isinstance(rule.severity, str) or rule.severity not in SEMGREP_SEVERITY:
        raise RuleError("bad_severity")
    doc = {
        "rules": [
            {
                "id": ID_PREFIX + _check_key(rule.key),
                "message": _check_message_title(rule.title),
                "severity": SEMGREP_SEVERITY[rule.severity],
                "metadata": {
                    "severity": rule.severity,
                    "confidence": "medium",
                    "why": rule.guidance or rule.title,
                    "category": "standard",
                    "fix": "",
                },
                **body,
            }
        ]
    }
    # Every scalar double-quoted: YAML 1.1 (PyYAML) and 1.2 (Semgrep) resolve plain scalars
    # differently (0o17, 1e3, yes/on, 1:20), so nothing is left to implicit resolution. A
    # very wide line keeps long strings on one line (no folded continuation lines).
    text = yaml.safe_dump(
        doc,
        sort_keys=True,
        default_flow_style=False,
        default_style='"',
        allow_unicode=False,
        width=1_000_000,
    )
    validate_rendered(text)
    return text


def validate_rendered(yaml_text: str) -> None:
    """Second structural check of a canonical rule file before it is mounted for Semgrep."""
    data = _parse(yaml_text, max_len=RENDERED_MAX, loader=_RenderedGuardLoader)
    if not isinstance(data, dict):
        raise RuleError("bad_yaml")
    if any(k != "rules" for k in data):
        raise RuleError("forbidden_key")
    rules = data.get("rules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        raise RuleError("bad_yaml")
    rule = rules[0]
    if any(k not in _RENDERED_KEYS for k in rule):
        raise RuleError("forbidden_key")
    if any(k not in rule for k in _RULE_REQUIRED):
        raise RuleError("bad_yaml")

    rule_id = rule["id"]
    if not isinstance(rule_id, str) or not rule_id.startswith(ID_PREFIX):
        raise RuleError("bad_key")
    _check_key(rule_id[len(ID_PREFIX) :])
    if _check_message_title(rule["message"]) != rule["message"]:
        raise RuleError("bad_title")
    if rule["severity"] not in _SEMGREP_LEVELS:
        raise RuleError("bad_severity")

    meta = rule["metadata"]
    if not isinstance(meta, dict):
        raise RuleError("bad_yaml")
    if any(k not in _META_KEYS for k in meta):
        raise RuleError("forbidden_key")
    if set(meta) != _META_KEYS:
        raise RuleError("bad_yaml")
    if meta["severity"] not in SEVERITIES or SEMGREP_SEVERITY[meta["severity"]] != rule["severity"]:
        raise RuleError("bad_severity")
    if meta["confidence"] != "medium" or meta["category"] != "standard" or meta["fix"] != "":
        raise RuleError("bad_yaml")
    if _check_guidance(meta["why"], WHY_MAX) != meta["why"]:
        raise RuleError("bad_guidance")

    _check_body({k: v for k, v in rule.items() if k in _TOP_KEYS})
