"""Locked-down Docker runner for analysis tools. The only place that spawns Docker.

Containers get no network, a read-only root, no capabilities, no privilege escalation,
pid/memory/cpu limits, an unprivileged user, a small noexec tmpfs, and read-only bind
mounts of the snapshot (``/src``) and rules (``/rules``). Images are never pulled.

stderr is never captured (DEVNULL): docker-level failures are classified by exit code
alone (125/126/127), so tool or daemon messages can never reach results or logs.
"""

import logging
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


def _mount(path: Path, target: str) -> str:
    source = str(Path(path).resolve())
    if any(c in source for c in _BAD_MOUNT_CHARS):
        raise ValueError(f"unsupported character in mount source: {source!r}")
    return f"type=bind,source={source},target={target},readonly"


def _argv(spec: ContainerSpec, settings: Settings, name: str) -> list[str]:
    mounts = ["--mount", _mount(spec.src_dir, "/src")]
    if spec.rules_dir is not None:
        mounts += ["--mount", _mount(spec.rules_dir, "/rules")]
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
        spec.image, *spec.args,
    ]


def _kill_container(settings: Settings, name: str, popen) -> None:
    """Best-effort ``docker kill <name>``; every error is ignored."""
    try:
        killer = popen(
            [settings.docker_bin, "kill", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    try:
        killer.wait(timeout=_KILL_WAIT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        try:
            killer.kill()
        except OSError:
            pass


def _stop(proc) -> None:
    """Kill the local docker CLI process and reap it (best effort)."""
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=_REAP_SECONDS)
    except (OSError, subprocess.SubprocessError):
        pass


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
        except (OSError, ValueError):
            return
        finally:
            done.set()

    reader = threading.Thread(target=read_stdout, name=f"{name}-stdout", daemon=True)
    reader.start()

    deadline = start + settings.tool_timeout_seconds
    status = None
    try:
        while True:
            if overflow.is_set():
                status = "output_too_large"
                break
            if proc.poll() is not None:
                break
            if time.monotonic() >= deadline:
                status = "timeout"
                break
            done.wait(_POLL_SECONDS)
            if done.is_set() and not overflow.is_set():
                # stdout closed: the process is exiting; wait for it within the deadline.
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    status = "timeout"
                    break
                break
    finally:
        if status is not None:
            _kill_container(settings, name, popen)
            _stop(proc)
        reader.join(_JOIN_SECONDS)
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass

    if status is None and overflow.is_set():
        status = "output_too_large"
        _kill_container(settings, name, popen)
    if status is not None:
        logger.debug("tool container %s: %s", name, status)
        return result(status, None)
    if reader.is_alive():
        _stop(proc)
        logger.debug("tool container %s: stdout reader did not finish", name)
        return result("failed", proc.returncode)

    code = proc.returncode
    logger.debug("tool container exited with code %s", code)
    if code in _DOCKER_UNAVAILABLE_CODES:
        return result("unavailable", code)
    return result("ok", code, b"".join(chunks))
