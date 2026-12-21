"""Starter standards packs: the default rules an owner can adopt per ecosystem.

Pure data. Nothing here is enforced until the owner adopts a pack (Task 4 copies the
rules into the organisation's own rules). Every rule passes
``app.standards.rules.validate_rule_fields`` for its pack's ecosystem:

- ``executable`` rules carry a Semgrep rule *body* (``languages`` plus one pattern
  operator, exactly what an owner would paste; ``id``/``message``/``severity``/
  ``metadata`` are added by ``build_semgrep_yaml``), a short ``guidance`` used as the
  finding's "why", and two source samples: ``sample_bad`` must be matched and
  ``sample_good`` must not.
- ``guidance`` rules carry owner-readable text the AI review applies; no Semgrep body
  and no samples.

Severities stay ``medium``/``low``/``info``: an adopted pack must not turn ordinary pull
requests into ``request_changes``. Keys are unique across all packs because adopted
rules share one key space per organisation.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

__all__ = ["PACKS", "Pack", "PackRule", "get_pack", "pack_summaries"]


@dataclass(frozen=True)
class PackRule:
    key: str
    title: str
    kind: str  # "executable" | "guidance"
    severity: str
    guidance: str | None
    semgrep_yaml: str | None
    sample_bad: str | None
    sample_good: str | None


@dataclass(frozen=True)
class Pack:
    id: str
    ecosystem: str
    title: str
    description: str
    rules: tuple[PackRule, ...]


def _exec(
    key: str, title: str, severity: str, why: str, body: str, bad: str, good: str
) -> PackRule:
    return PackRule(key, title, "executable", severity, why, body, bad, good)


def _guide(key: str, title: str, severity: str, text: str) -> PackRule:
    return PackRule(key, title, "guidance", severity, text, None, None, None)


# ---------------------------------------------------------------- python

_PYTHON = Pack(
    id="python-core",
    ecosystem="python",
    title="Python core",
    description=(
        "Everyday Python hygiene: no bare except clauses, no mutable default arguments, "
        "no stray print calls, plus review guidance on function size, type hints, "
        "error handling and secrets."
    ),
    rules=(
        _exec(
            "no-bare-except",
            "Do not use a bare except clause",
            "medium",
            "A bare except also catches KeyboardInterrupt and SystemExit and hides "
            "programming errors. Catch the specific exceptions you expect, or at least "
            "Exception.",
            """\
languages: [python]
pattern-either:
  - pattern: |
      try:
          ...
      except:
          ...
  - pattern: |
      try:
          ...
      except:
          ...
      else:
          ...
  - pattern: |
      try:
          ...
      except:
          ...
      finally:
          ...
  - pattern: |
      try:
          ...
      except:
          ...
      else:
          ...
      finally:
          ...
""",
            """\
def plain(path):
    try:
        return open(path).read()
    except:
        return None


def after_typed(path):
    try:
        return open(path).read()
    except OSError:
        return None
    except:
        return ""


def with_else(path):
    try:
        data = open(path).read()
    except:
        data = None
    else:
        data = data.strip()
    return data


def with_finally(handle):
    try:
        return handle.read()
    except:
        return None
    finally:
        handle.close()


def with_else_finally(handle):
    try:
        data = handle.read()
    except:
        data = None
    else:
        data = data.strip()
    finally:
        handle.close()
    return data
""",
            """\
def typed(path):
    try:
        return open(path).read()
    except OSError:
        return None


def with_finally(handle):
    try:
        return handle.read()
    except Exception:
        return None
    finally:
        handle.close()


def with_else(path):
    try:
        data = open(path).read()
    except (ValueError, KeyError):
        data = None
    else:
        data = data.strip()
    return data


def no_handler(handle):
    try:
        return handle.read()
    finally:
        handle.close()
""",
        ),
        _exec(
            "no-mutable-default-args",
            "Do not use a mutable value as a default argument",
            "medium",
            "Default values are created once, when the function is defined, so a list, "
            "dict or set default is shared between calls and keeps changes from earlier "
            "calls. Default to None and create the value inside the function.",
            """\
languages: [python]
pattern-either:
  - pattern: |
      def $FUNC(..., $ARG=[...], ...):
          ...
  - pattern: |
      def $FUNC(..., $ARG={...}, ...):
          ...
  - pattern: |
      def $FUNC(..., $ARG=list(), ...):
          ...
  - pattern: |
      def $FUNC(..., $ARG=dict(), ...):
          ...
  - pattern: |
      def $FUNC(..., $ARG=set(), ...):
          ...
""",
            """\
def add_item(item, items=[]):
    items.append(item)
    return items
""",
            """\
def add_item(item, items=None):
    if items is None:
        items = []
    items.append(item)
    return items
""",
        ),
        _exec(
            "no-print-statements",
            "Use logging instead of print",
            "low",
            "print output has no level, no timestamp and cannot be turned off in "
            "production. Use the logging module so output can be filtered and routed.",
            """\
languages: [python]
patterns:
  - pattern: print(...)
  - pattern-not-inside: |
      if __name__ == "__main__":
          ...
""",
            """\
def total(values):
    result = sum(values)
    print(result)
    return result
""",
            """\
import logging

logger = logging.getLogger(__name__)


def total(values):
    result = sum(values)
    logger.debug("total %s", result)
    return result


if __name__ == "__main__":
    print(total([1, 2, 3]))
""",
        ),
        _guide(
            "functions-have-single-purpose",
            "Functions do one thing",
            "low",
            "Keep each function focused on a single task. When a changed function mixes "
            "unrelated work (for example parsing, database access and formatting), "
            "split it into smaller named functions.",
        ),
        _guide(
            "public-functions-have-type-hints",
            "Public functions have type hints",
            "low",
            "Give every new or changed public function and method type hints for its "
            "parameters and return value. Private helpers (names starting with an "
            "underscore) may omit them.",
        ),
        _guide(
            "errors-are-not-swallowed",
            "Errors are not silently swallowed",
            "medium",
            "Do not catch an exception and then ignore it with pass or a bare return. "
            "Handle it, log it with context, or let it propagate.",
        ),
        _guide(
            "no-secrets-in-code",
            "No secrets in source code",
            "medium",
            "Never hard-code passwords, API keys, tokens or connection strings. Read "
            "them from environment variables or a secrets manager.",
        ),
    ),
)

# ---------------------------------------------------------------- javascript / typescript

_JS_TS = Pack(
    id="js_ts-core",
    ecosystem="js_ts",
    title="JavaScript and TypeScript core",
    description=(
        "Everyday JavaScript and TypeScript hygiene: no console.log, no var, strict "
        "equality and no empty catch blocks, plus review guidance on async error "
        "handling, component size and the any type."
    ),
    rules=(
        _exec(
            "no-console-log",
            "Do not leave console.log calls in code",
            "low",
            "console.log calls are usually debugging leftovers; they clutter the console "
            "and can leak data in production. Use the project's logger or remove them.",
            """\
languages: [javascript, typescript]
pattern: console.log(...)
""",
            """\
function total(values) {
  const result = values.reduce((a, b) => a + b, 0);
  console.log(result);
  return result;
}
""",
            """\
function total(values) {
  const result = values.reduce((a, b) => a + b, 0);
  logger.debug("total", result);
  return result;
}
""",
        ),
        _exec(
            "no-var",
            "Use let or const instead of var",
            "low",
            "var is function-scoped and hoisted, which causes surprising bugs in loops "
            "and closures. Use const by default and let when the value is reassigned.",
            """\
languages: [javascript, typescript]
patterns:
  - pattern-either:
      - pattern: var $X = $VALUE;
      - pattern: var $X;
  - pattern-not: let $X = $VALUE;
  - pattern-not: const $X = $VALUE;
  - pattern-not: let $X;
""",
            """\
function count(items) {
  var total = 0;
  var last;
  for (const item of items) {
    total += item;
    last = item;
  }
  return total + (last || 0);
}
""",
            """\
function count(items) {
  let total = 0;
  let last;
  for (const item of items) {
    total += item;
    last = item;
  }
  return total + (last || 0);
}
""",
        ),
        _exec(
            "no-double-equals",
            "Use === and !== instead of == and !=",
            "medium",
            "== and != convert types before comparing, so values like 0, '' and '0' "
            "compare equal in surprising ways. Use === and !==; comparing with null "
            "(x == null or null == x) is allowed because it also covers undefined. "
            "x == undefined is flagged: write x == null instead.",
            """\
languages: [javascript, typescript]
patterns:
  - pattern-either:
      - pattern: $A == $B
      - pattern: $A != $B
  - pattern-not: $A == null
  - pattern-not: $A != null
  - pattern-not: null == $B
  - pattern-not: null != $B
""",
            """\
function isZero(value) {
  return value == 0;
}

function isFilled(value) {
  return value != '';
}

function isUndefined(value) {
  return value == undefined;
}
""",
            """\
function isZero(value) {
  return value === 0;
}

function isFilled(value) {
  return value !== '';
}

function isMissing(value) {
  return value == null;
}

function isPresent(value) {
  return value != null;
}

function isMissingReversed(value) {
  return null == value;
}

function isPresentReversed(value) {
  return null != value;
}
""",
        ),
        _exec(
            "no-empty-catch",
            "Do not leave a catch block empty",
            "low",
            "An empty catch block hides failures, so the program carries on in a broken "
            "state with no trace of the error. Handle the error, log it, or rethrow it."
            " A handler that holds only a comment is still flagged; to ignore an "
            "error on purpose, log it or handle it explicitly.",
            """\
languages: [javascript, typescript]
pattern-either:
  - pattern: |
      try { ... } catch ($ERR) { }
  - pattern: |
      try { ... } catch { }
  - pattern: |
      try { ... } catch ($ERR) { } finally { ... }
  - pattern: |
      try { ... } catch { } finally { ... }
""",
            """\
function withBinding(text) {
  try {
    return JSON.parse(text);
  } catch (err) {
  }
  return null;
}

function withoutBinding(text) {
  try {
    return JSON.parse(text);
  } catch {
  }
  return null;
}

function withFinally(text) {
  try {
    return JSON.parse(text);
  } catch (err) {
  } finally {
    done();
  }
  return null;
}

function withoutBindingFinally(text) {
  try {
    return JSON.parse(text);
  } catch {
  } finally {
    done();
  }
  return null;
}

function commentOnly(text) {
  try {
    return JSON.parse(text);
  } catch (err) {
    // ignore
  }
  return null;
}
""",
            """\
function handled(text) {
  try {
    return JSON.parse(text);
  } catch (err) {
    logger.warn("invalid JSON", err);
  }
  return null;
}

function handledFinally(text) {
  try {
    return JSON.parse(text);
  } catch {
    logger.warn("invalid JSON");
  } finally {
    done();
  }
  return null;
}

function noCatch(text) {
  try {
    return JSON.parse(text);
  } finally {
    done();
  }
}
""",
        ),
        _guide(
            "async-errors-are-handled",
            "Async errors are handled",
            "medium",
            "Every awaited call or returned promise must have its failure handled: use "
            "try/catch around await, a .catch() handler, or let the error propagate to "
            "a caller that handles it. Do not leave floating promises.",
        ),
        _guide(
            "components-are-small",
            "UI components stay small",
            "low",
            "Keep each UI component focused on one piece of the interface. When a "
            "changed component grows large or mixes data fetching, state logic and "
            "markup, split it into smaller components or hooks.",
        ),
        _guide(
            "no-any-without-reason",
            "TypeScript any needs a reason",
            "low",
            "Do not use the TypeScript any type in new code without a comment that "
            "explains why. Prefer a precise type, a generic, or unknown with a type "
            "check.",
        ),
    ),
)

# ---------------------------------------------------------------- php

_PHP = Pack(
    id="php-core",
    ecosystem="php",
    title="PHP core",
    description=(
        "Everyday PHP hygiene: no var_dump, no error suppression operator, no extract, "
        "request superglobals read in one place, plus review guidance on prepared "
        "statements, input validation and PSR-12 naming."
    ),
    rules=(
        _exec(
            "no-var-dump",
            "Do not leave var_dump calls in code",
            "low",
            "var_dump is a debugging aid; left in code it prints internal data to users "
            "and breaks responses. Remove it or use the project's logger.",
            """\
languages: [php]
pattern: var_dump(...);
""",
            """\
<?php
function total(array $values) {
    $result = array_sum($values);
    var_dump($result);
    return $result;
}
""",
            """\
<?php
function total(array $values) {
    $result = array_sum($values);
    error_log("total " . $result);
    return $result;
}
""",
        ),
        _exec(
            "no-error-suppression-operator",
            "Do not suppress errors with the @ operator",
            "medium",
            "The @ operator silences warnings and errors, so failures go unnoticed and "
            "are hard to debug. Check the result and handle the failure explicitly.",
            """\
languages: [php]
pattern: '@$EXPR'
""",
            """\
<?php
function readConfig($path) {
    $text = @file_get_contents($path);
    return $text;
}
""",
            """\
<?php
function readConfig($path) {
    if (!is_readable($path)) {
        return null;
    }
    return file_get_contents($path);
}
""",
        ),
        _exec(
            "no-extract",
            "Do not use extract",
            "medium",
            "extract creates variables from array keys, which can silently overwrite "
            "existing variables and makes code hard to follow. Read the values you need "
            "from the array explicitly.",
            """\
languages: [php]
pattern: extract(...)
""",
            """\
<?php
function render(array $data) {
    extract($data);
    return $title;
}
""",
            """\
<?php
function render(array $data) {
    $title = $data['title'] ?? '';
    return $title;
}
""",
        ),
        _exec(
            "no-direct-request-superglobals",
            "Read request data through the request layer",
            "info",
            "Reading $_GET, $_POST, $_REQUEST or $_COOKIE throughout the code spreads "
            "unvalidated input everywhere. Read request data in one place (a request "
            "object or controller) and pass validated values on.",
            """\
languages: [php]
pattern-either:
  - pattern: $_GET
  - pattern: $_POST
  - pattern: $_REQUEST
  - pattern: $_COOKIE
""",
            """\
<?php
function currentPage() {
    return (int) $_GET['page'];
}
""",
            """\
<?php
function currentPage($request) {
    return (int) $request->query('page', 1);
}
""",
        ),
        _guide(
            "use-prepared-statements",
            "Database queries use prepared statements",
            "medium",
            "Build every SQL query with prepared statements and bound parameters (PDO "
            "or mysqli). Never put variables into SQL text by concatenation or string "
            "interpolation.",
        ),
        _guide(
            "validate-request-input",
            "Request input is validated",
            "medium",
            "Validate and normalise every value that comes from a request (type, "
            "length, allowed values) before using it, ideally with the framework's "
            "validation layer.",
        ),
        _guide(
            "follow-psr-12-naming",
            "Code follows PSR-12 and PSR-1 naming",
            "low",
            "Use StudlyCaps for class names, camelCase for method names and UPPER_CASE "
            "for class constants, and follow PSR-12 formatting in new and changed code.",
        ),
    ),
)

# ---------------------------------------------------------------- dart

_DART = Pack(
    id="dart-core",
    ecosystem="dart",
    title="Dart and Flutter core",
    description=(
        "Everyday Dart and Flutter hygiene: no print calls and no empty catch blocks, "
        "plus review guidance on disposing controllers, keeping logic out of widgets "
        "and the null assertion operator."
    ),
    rules=(
        _exec(
            "dart-no-print",
            "Use a logger instead of print",
            "low",
            "print output cannot be filtered or turned off in release builds. Use a "
            "logger, or debugPrint for temporary debugging output.",
            """\
languages: [dart]
pattern: print(...)
""",
            """\
int total(List<int> values) {
  final result = values.fold(0, (a, b) => a + b);
  print(result);
  return result;
}
""",
            """\
int total(List<int> values) {
  final result = values.fold(0, (a, b) => a + b);
  log.fine('total $result');
  return result;
}
""",
        ),
        _exec(
            "dart-no-empty-catch",
            "Do not leave a catch block empty",
            "low",
            "An empty catch block hides failures, so the app carries on in a broken "
            "state with no trace of the error. Handle the error, log it, or rethrow it."
            " A handler that holds only a comment is still flagged; to ignore an "
            "error on purpose, log it or handle it explicitly.",
            """\
languages: [dart]
pattern-either:
  - pattern: |
      try {
        ...
      } catch ($ERR) {
      }
  - pattern: |
      try {
        ...
      } catch ($ERR, $STACK) {
      }
  - pattern: |
      try {
        ...
      } on $TYPE catch ($ERR) {
      }
  - pattern: |
      try {
        ...
      } on $TYPE catch ($ERR, $STACK) {
      }
  - pattern: |
      try {
        ...
      } on $TYPE {
      }
  - pattern: |
      try {
        ...
      } catch ($ERR) {
      } finally {
        ...
      }
  - pattern: |
      try {
        ...
      } catch ($ERR, $STACK) {
      } finally {
        ...
      }
  - pattern: |
      try {
        ...
      } on $TYPE catch ($ERR) {
      } finally {
        ...
      }
  - pattern: |
      try {
        ...
      } on $TYPE catch ($ERR, $STACK) {
      } finally {
        ...
      }
  - pattern: |
      try {
        ...
      } on $TYPE {
      } finally {
        ...
      }
""",
            """\
int plain(String text) {
  try {
    return int.parse(text);
  } catch (e) {
  }
  return 0;
}

int withStack(String text) {
  try {
    return int.parse(text);
  } catch (e, st) {
  }
  return 0;
}

int typed(String text) {
  try {
    return int.parse(text);
  } on FormatException catch (e) {
  }
  return 0;
}

int typedWithStack(String text) {
  try {
    return int.parse(text);
  } on FormatException catch (e, st) {
  }
  return 0;
}

int typedNoBinding(String text) {
  try {
    return int.parse(text);
  } on FormatException {
  }
  return 0;
}

int withFinally(String text) {
  try {
    return int.parse(text);
  } catch (e) {
  } finally {
    done();
  }
  return 0;
}

int commentOnly(String text) {
  try {
    return int.parse(text);
  } catch (e) {
    // ignore
  }
  return 0;
}
""",
            """\
int handled(String text) {
  try {
    return int.parse(text);
  } catch (e, st) {
    log.warning('invalid number', e, st);
  }
  return 0;
}

int typedHandled(String text) {
  try {
    return int.parse(text);
  } on FormatException {
    log.warning('invalid number');
  }
  return 0;
}

int noCatch(String text) {
  try {
    return int.parse(text);
  } finally {
    done();
  }
}
""",
        ),
        _guide(
            "dispose-controllers",
            "Controllers and subscriptions are disposed",
            "medium",
            "Every controller, focus node, animation controller or stream subscription "
            "created in a State object must be disposed or cancelled in dispose().",
        ),
        _guide(
            "avoid-business-logic-in-widgets",
            "Business logic stays out of widgets",
            "low",
            "Keep widgets focused on layout and presentation. Move data loading, "
            "validation and business rules into separate classes (services, "
            "repositories, view models or state notifiers).",
        ),
        _guide(
            "no-bang-without-null-check",
            "Null assertion (!) only after a check",
            "medium",
            "Do not use the null assertion operator (!) unless the value has just been "
            "checked for null or is guaranteed non-null by the surrounding code. Prefer "
            "null-aware operators (?., ??) or an explicit check.",
        ),
    ),
)

PACKS: MappingProxyType[str, Pack] = MappingProxyType(
    {pack.id: pack for pack in (_PYTHON, _JS_TS, _PHP, _DART)}
)


def get_pack(pack_id: str) -> Pack | None:
    """The pack with this exact id; ``None`` for an unknown id or a non-string."""
    if not isinstance(pack_id, str):
        return None
    return PACKS.get(pack_id)


def pack_summaries() -> list[dict]:
    """One fresh dict per pack, in ``PACKS`` order."""
    return [
        {
            "id": pack.id,
            "ecosystem": pack.ecosystem,
            "title": pack.title,
            "description": pack.description,
            "rule_count": len(pack.rules),
            "executable_count": sum(r.kind == "executable" for r in pack.rules),
        }
        for pack in PACKS.values()
    ]
