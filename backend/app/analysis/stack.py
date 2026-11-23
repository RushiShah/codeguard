"""Technology detection: which language ecosystems and frameworks a snapshot uses.

Manifest contents are treated strictly as data: parsed with json / regular
expressions only, never evaluated, imported or loaded with an object-constructing
YAML loader. Any problem with a manifest means that manifest is skipped.
"""

import json
import re
from collections.abc import Callable

MAX_MANIFESTS = 200
MAX_MANIFEST_BYTES = 1024 * 1024

_EXT_ECOSYSTEM = {
    "php": "php",
    "js": "js_ts", "jsx": "js_ts", "ts": "js_ts", "tsx": "js_ts", "mjs": "js_ts", "cjs": "js_ts",
    "py": "python",
    "dart": "dart",
}
_MANIFEST_ECOSYSTEM = {
    "composer.json": "php",
    "package.json": "js_ts",
    "pyproject.toml": "python",
    "pipfile": "python",
    "pubspec.yaml": "dart",
}
_REQUIREMENTS_RE = re.compile(r"^requirements[^/]*\.txt$", re.IGNORECASE)

_NODE_SERVER_DEPS = {"express", "@nestjs/core", "fastify", "koa", "@hapi/hapi"}
_NODE_UI_DEPS = {"react", "next", "vue"}
_PY_FRAMEWORKS = {"fastapi", "django", "flask"}

# A requirement name at the start of a string, then end / extras / specifier / marker.
_REQ_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:$|[\[<>=!~;@(])")
_QUOTED_RE = re.compile(r"\"([^\"\n]*)\"|'([^'\n]*)'")
_KEY_RE = re.compile(r"^\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)[\"']?\s*=")


def _manifest_kind(path: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    lower = name.lower()
    if lower in _MANIFEST_ECOSYSTEM:
        return lower
    if _REQUIREMENTS_RE.match(name):
        return "requirements"
    return None


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _load_text(path: str, read: Callable[[str], bytes]) -> str | None:
    try:
        data = read(path)
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_MANIFEST_BYTES:
            return None
        if b"\x00" in data:
            return None
        return bytes(data).decode("utf-8-sig")
    except Exception:  # noqa: BLE001 - detection must never fail the build
        return None


def _load_json_object(text: str) -> dict | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError, MemoryError):
        return None
    return value if isinstance(value, dict) else None


def _dep_names(obj: dict, *sections: str) -> set[str]:
    names: set[str] = set()
    for section in sections:
        value = obj.get(section)
        if isinstance(value, dict):
            names.update(k for k in value if isinstance(k, str))
    return names


def _python_names(kind: str, text: str) -> set[str]:
    found: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if kind == "requirements":
            if line.startswith("-"):
                continue
            m = _REQ_RE.match(line)
            if m:
                found.add(_norm(m.group(1)))
            continue
        # pyproject.toml / Pipfile: `name = ...` table keys and quoted requirement strings
        key = _KEY_RE.match(line)
        if key:
            found.add(_norm(key.group(1)))
        for q in _QUOTED_RE.finditer(line):
            m = _REQ_RE.match((q.group(1) if q.group(1) is not None else q.group(2)).strip())
            if m:
                found.add(_norm(m.group(1)))
    return found


def _pubspec_is_flutter(text: str) -> bool:
    section = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace():
            section = raw.split(":", 1)[0].strip()
            continue
        stripped = raw.strip()
        if re.match(r"^sdk:\s*[\"']?flutter[\"']?\s*(#.*)?$", stripped):
            return True
        if section == "dependencies" and re.match(r"^flutter:\s*(#.*)?$", stripped) and (
            len(raw) - len(raw.lstrip()) <= 4
        ):
            return True
    return False


def detect_stack(paths: list[str], read: Callable[[str], bytes]) -> dict:
    ecosystems: set[str] = set()
    frameworks: set[str] = set()

    manifests: list[tuple[str, str]] = []
    has_artisan = False
    for path in paths:
        name = path.rsplit("/", 1)[-1]
        if "." in name:
            eco = _EXT_ECOSYSTEM.get(name.rsplit(".", 1)[1].lower())
            if eco:
                ecosystems.add(eco)
        if name == "artisan":
            has_artisan = True
        segments = path.split("/")
        if name == "wp-config.php" or "wp-content" in segments or "wp-includes" in segments:
            frameworks.add("wordpress")
        kind = _manifest_kind(path)
        if kind:
            manifests.append((path, kind))

    manifests.sort()
    for _path, kind in manifests:
        ecosystems.add("python" if kind == "requirements" else _MANIFEST_ECOSYSTEM[kind])

    node_deps: set[str] = set()
    node_seen = False
    composer_deps: set[str] = set()
    py_names: set[str] = set()
    flutter = False

    for path, kind in manifests[:MAX_MANIFESTS]:
        text = _load_text(path, read)
        if text is None:
            continue
        if kind == "package.json":
            obj = _load_json_object(text)
            if obj is not None:
                node_seen = True
                node_deps |= _dep_names(
                    obj, "dependencies", "devDependencies", "peerDependencies")
        elif kind == "composer.json":
            obj = _load_json_object(text)
            if obj is not None:
                composer_deps |= _dep_names(obj, "require", "require-dev")
        elif kind == "pubspec.yaml":
            flutter = flutter or _pubspec_is_flutter(text)
        else:
            py_names |= _python_names(kind, text)

    if has_artisan and "laravel/framework" in composer_deps:
        frameworks.add("laravel")
    if composer_deps & {"symfony/framework-bundle", "symfony/symfony"}:
        frameworks.add("symfony")
    if composer_deps & {"johnpbloch/wordpress", "roots/wordpress"}:
        frameworks.add("wordpress")

    for dep, fw in (("react", "react"), ("next", "nextjs"), ("express", "express"),
                    ("@nestjs/core", "nestjs")):
        if dep in node_deps:
            frameworks.add(fw)
    if node_seen and (node_deps & _NODE_SERVER_DEPS or not node_deps & _NODE_UI_DEPS):
        frameworks.add("node")

    frameworks |= py_names & _PY_FRAMEWORKS
    if flutter:
        frameworks.add("flutter")

    return {"ecosystems": sorted(ecosystems), "frameworks": sorted(frameworks)}
