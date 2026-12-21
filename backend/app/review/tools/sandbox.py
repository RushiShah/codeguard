"""Locked-down Docker runner for analysis tools. The only place that spawns Docker.

Containers get no network, a read-only root, no capabilities, no privilege escalation,
pid/memory/cpu limits, an unprivileged user, a small noexec tmpfs, and read-only bind
mounts of the snapshot (``/src``), rules (``/rules``) and, when a run has owner
standards, the per-run standards directory (``/standards``). Images are never pulled.
Masked snapshot files are hidden behind a read-only bind mount of an empty file.
Validated environment variables (``ContainerSpec.env``) are passed with ``-e``.

stderr is never captured (DEVNULL): docker-level failures are classified by exit code
alone (125/126/127), so tool or daemon messages can never reach results or logs.
"""

import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

from app.config import Settings
from app.review.tools.types import ContainerResult, ContainerSpec

logger = logging.getLogger(__name__)

_CHUNK = 65536
_POLL_SECONDS = 0.05
_KILL_WAIT_SECONDS = 30
_REAP_SECONDS = 10
_JOIN_SECONDS = 10
# Exit codes produced by the docker CLI itself (run failure, cannot invoke, not found).
_DOCKER_UNAVAILABLE_CODES = frozenset({125, 126, 127})
# Characters that would break or inject into the --mount CSV value.
_BAD_MOUNT_CHARS = (",", '"', "\n", "\r", "\x00")
_BS = chr(92)
# Environment variable names: a conservative identifier (so never "=" or a leading "-").
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BAD_ENV_CHARS = ("\x00", "\n", "\r")
# backend/ (this file is backend/app/review/tools/sandbox.py).
_BACKEND_DIR = Path(__file__).resolve().parents[3]


def _mount(path: Path, target: str) -> str:
    source = str(Path(path).resolve())
    if any(c in source for c in _BAD_MOUNT_CHARS):
        raise ValueError(f"unsupported character in mount source: {source!r}")
    return f"type=bind,source={source},target={target},readonly"


def _mask_target(raw: object) -> str:
    """``/src/<raw>`` for a safe snapshot-relative mask path; ValueError otherwise."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"invalid mask path: {raw!r}")
    if any(c in raw for c in (*_BAD_MOUNT_CHARS, _BS)) or raw.startswith("/"):
        raise ValueError(f"invalid mask path: {raw!r}")
    if len(raw) >= 2 and raw[1] == ":":
        raise ValueError(f"invalid mask path: {raw!r}")
    if any(seg in ("", ".", "..") for seg in raw.split("/")):
        raise ValueError(f"invalid mask path: {raw!r}")
    return f"/src/{raw}"


def _env_flags(env: dict[str, str]) -> list[str]:
    """``-e KEY=VALUE`` pairs; ValueError for an unsafe name or value."""
    flags: list[str] = []
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_KEY.fullmatch(key):
            raise ValueError(f"invalid environment variable name: {key!r}")
        if not isinstance(value, str) or any(c in value for c in _BAD_ENV_CHARS):
            raise ValueError(f"invalid value for environment variable {key}")
        flags += ["-e", f"{key}={value}"]
    return flags


def resolve_rules_dir(settings: Settings) -> Path:
    """``settings.rules_dir``; a relative path is resolved against ``backend/``."""
    rules = Path(settings.rules_dir)
    if not rules.is_absolute():
        rules = _BACKEND_DIR / rules
    return rules


def resolve_standards_tmp_dir(settings: Settings) -> Path:
    """``settings.standards_tmp_dir`` (relative to ``backend/``); ValueError when the path
    holds a character that a ``--mount`` value cannot carry safely."""
    raw = settings.standards_tmp_dir
    if not isinstance(raw, str) or not raw.strip() or any(c in raw for c in _BAD_MOUNT_CHARS):
        raise ValueError("unsupported standards_tmp_dir")
    root = Path(raw)
    if not root.is_absolute():
        root = _BACKEND_DIR / root
    if any(c in str(root.resolve()) for c in _BAD_MOUNT_CHARS):
        raise ValueError("unsupported standards_tmp_dir")
    return root


def _empty_file(settings: Settings) -> Path:
    """The zero-byte file mounted over masked paths: ``<rules_dir>/empty``."""
    return resolve_rules_dir(settings) / "empty"


def _argv(spec: ContainerSpec, settings: Settings, name: str) -> list[str]:
    mounts = ["--mount", _mount(spec.src_dir, "/src")]
    if spec.rules_dir is not None:
        mounts += ["--mount", _mount(spec.rules_dir, "/rules")]
    if spec.standards_dir is not None:
        mounts += ["--mount", _mount(spec.standards_dir, "/standards")]
    if spec.mask_files:
        targets = [_mask_target(m) for m in spec.mask_files]
        empty = _empty_file(settings)
        for target in targets:
            mounts += ["--mount", _mount(empty, target)]
    env = _env_flags(spec.env)
    return [
        settings.docker_bin, "run", "--rm", "--name", name,
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(settings.tool_pids_limit),
        "--memory", settings.tool_memory,
        "--cpus", settings.tool_cpus,
        "--user", "65534:65534",
        "--pull", "never",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        *mounts,
        *env,
        spec.image, *spec.args,
    ]


def _docker_best_effort(settings: Settings, popen, args: list[str]) -> None:
    """Run ``docker <args>`` with a bounded wait; every error is swallowed.

    If the wait times out the helper process is killed and reaped (bounded) so it
    never lingers as a zombie.
    """
    try:
        helper = popen(
            [settings.docker_bin, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return
    try:
        helper.wait(timeout=_KILL_WAIT_SECONDS)
        return
    except Exception:
        pass
    try:
        helper.kill()
    except Exception:
        pass
    try:
        helper.wait(timeout=_REAP_SECONDS)
    except Exception:
        pass


def _stop(proc) -> None:
    """Kill the local docker CLI process and reap it (best effort, bounded)."""
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=_REAP_SECONDS)
    except Exception:
        pass


def _cleanup(settings: Settings, name: str, popen, proc) -> None:
    """Abnormal-exit teardown: never leave the container behind.

    The docker CLI is killed first so it cannot go on to create or start the container;
    then ``docker kill`` stops it and ``docker rm -f`` removes it even if the kill failed
    or raced a container still in ``created``. Killing only the CLI does not stop a
    container, hence both daemon-side steps. Each step runs even if an earlier one is
    interrupted (e.g. a second KeyboardInterrupt).
    """
    try:
        _stop(proc)
    finally:
        try:
            _docker_best_effort(settings, popen, ["kill", name])
        finally:
            _docker_best_effort(settings, popen, ["rm", "-f", name])


def run_container(
    spec: ContainerSpec, settings: Settings, *, popen=subprocess.Popen
) -> ContainerResult:
    name = f"cg-{uuid4().hex[:12]}"
    argv = _argv(spec, settings, name)
    start = time.monotonic()

    def result(status: str, exit_code: int | None, stdout: bytes = b"") -> ContainerResult:
        return ContainerResult(status, exit_code, stdout, int((time.monotonic() - start) * 1000))

    try:
        proc = popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return result("unavailable", None)
    except OSError:
        return result("failed", None)

    cap = settings.tool_max_output_bytes
    chunks: list[bytes] = []
    overflow = threading.Event()
    read_error = threading.Event()
    done = threading.Event()

    def read_stdout() -> None:
        total = 0
        try:
            while True:
                chunk = proc.stdout.read(_CHUNK)
                if not chunk:
                    return
                total += len(chunk)
                if total > cap:
                    overflow.set()
                    return
                chunks.append(chunk)
        except Exception:
            read_error.set()
        finally:
            done.set()

    deadline = start + settings.tool_timeout_seconds
    status = None
    # Anything other than a clean, fully-read exit tears the container down: timeout,
    # output cap, reader failure, and any exception (including KeyboardInterrupt).
    abnormal = True
    reader = threading.Thread(target=read_stdout, name=f"{name}-stdout", daemon=True)
    try:
        reader.start()
        while True:
            if overflow.is_set():
                status = "output_too_large"
                break
            if read_error.is_set():
                status = "failed"
                break
            if proc.poll() is not None:
                break
            if time.monotonic() >= deadline:
                status = "timeout"
                break
            if done.wait(_POLL_SECONDS) and not overflow.is_set() and not read_error.is_set():
                # stdout hit EOF: the process is exiting; wait for it within the deadline.
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    status = "timeout"
                break
        if status is None:
            reader.join(_JOIN_SECONDS)
            if overflow.is_set():
                status = "output_too_large"
            elif read_error.is_set() or reader.is_alive():
                status = "failed"
            else:
                abnormal = False
    finally:
        if abnormal:
            _cleanup(settings, name, popen, proc)
        if reader.ident is not None:
            reader.join(_JOIN_SECONDS)
        try:
            proc.stdout.close()
        except Exception:
            pass

    if status is not None:
        logger.debug("tool container %s: %s", name, status)
        return result(status, None)

    code = proc.returncode
    logger.debug("tool container exited with code %s", code)
    if code in _DOCKER_UNAVAILABLE_CODES:
        return result("unavailable", code)
    return result("ok", code, b"".join(chunks))
