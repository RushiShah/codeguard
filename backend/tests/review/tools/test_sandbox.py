import dataclasses
import logging
import subprocess
import threading
from pathlib import Path

import pytest

from app.config import Settings
from app.review.tools.sandbox import run_container
from app.review.tools.types import ContainerResult, ContainerSpec, ToolFinding, ToolRunResult

STDERR_TEXT = b"Unable to find image 'secret-registry/x:1' locally SECRET-STDERR-MARKER"


def make_settings(**kw):
    return Settings(_env_file=None, **kw)


class FakeStream:
    """A stdout stand-in: yields queued chunks, then EOF, flood or block-until-killed."""

    def __init__(self, proc, chunks, tail):
        self.proc = proc
        self.chunks = list(chunks)
        self.tail = tail  # "eof" | "block" | "flood"
        self.closed = False

    def read(self, n=-1):
        if self.chunks:
            return self.chunks.pop(0)
        if self.tail == "flood" and not self.proc.killed.is_set():
            return b"x" * 1024
        if self.tail == "block":
            self.proc.killed.wait(10)
        return b""

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, argv, kwargs, *, code=0, chunks=(), tail="eof", exits=True):
        self.argv = argv
        self.kwargs = kwargs
        self.killed = threading.Event()
        self._code = code
        self._exits = exits
        self.returncode = None
        self.stdout = FakeStream(self, chunks, tail)
        self.stderr = None
        self.kill_calls = 0

    def poll(self):
        if self.returncode is None and (self._exits or self.killed.is_set()):
            self.returncode = self._code if not self.killed.is_set() else -9
        return self.returncode

    def wait(self, timeout=None):
        if self._exits or self.killed.is_set():
            return self.poll()
        if not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.poll()

    def kill(self):
        self.kill_calls += 1
        self.killed.set()


class FakePopen:
    """Records every spawn. `docker kill <name>` stops the matching run process."""

    def __init__(self, **behaviour):
        self.behaviour = behaviour
        self.calls = []
        self.run_proc = None

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[1] in ("kill", "rm"):
            if self.run_proc is not None:
                self.run_proc.killed.set()
            return FakeProc(argv, kwargs, code=0)
        self.run_proc = FakeProc(argv, kwargs, **self.behaviour)
        return self.run_proc

    @property
    def run_argv(self):
        return self.calls[0][0]

    @property
    def kill_argvs(self):
        return [argv for argv, _ in self.calls if argv[1] == "kill"]

    @property
    def rm_argvs(self):
        return [argv for argv, _ in self.calls if argv[1] == "rm"]

    @property
    def cleanup_argvs(self):
        return [argv for argv, _ in self.calls if argv[1] in ("kill", "rm")]


class HangingKiller:
    """A cleanup process whose first bounded wait times out."""

    def __init__(self):
        self.events = []

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if len(self.events) == 1:
            raise subprocess.TimeoutExpired("docker", timeout)
        return -9

    def kill(self):
        self.events.append(("kill", None))


def spec(tmp_path, rules=True, args=("--json", "/src")):
    src = tmp_path / "snap"
    src.mkdir(exist_ok=True)
    rules_dir = None
    if rules:
        rules_dir = tmp_path / "rules"
        rules_dir.mkdir(exist_ok=True)
    return ContainerSpec(image="example/tool:1.0", args=list(args), src_dir=src, rules_dir=rules_dir)


def test_argv_has_every_hardening_flag_in_order(tmp_path):
    fake = FakePopen(code=0)
    s = make_settings(docker_bin="dockerx", tool_pids_limit=99, tool_memory="512m", tool_cpus="0.5")
    sp = spec(tmp_path)
    run_container(sp, s, popen=fake)
    argv = fake.run_argv
    name = argv[4]
    assert name.startswith("cg-") and len(name) == 15
    assert all(c in "0123456789abcdef" for c in name[3:])
    assert argv == [
        "dockerx", "run", "--rm", "--name", name,
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "99",
        "--memory", "512m",
        "--cpus", "0.5",
        "--user", "65534:65534",
        "--pull", "never",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        "--mount", f"type=bind,source={(tmp_path / 'snap').resolve()},target=/src,readonly",
        "--mount", f"type=bind,source={(tmp_path / 'rules').resolve()},target=/rules,readonly",
        "example/tool:1.0", "--json", "/src",
    ]


def test_argv_without_rules_has_no_rules_mount(tmp_path):
    fake = FakePopen(code=0)
    run_container(spec(tmp_path, rules=False), make_settings(), popen=fake)
    argv = fake.run_argv
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "--mount"]
    assert mounts == [f"type=bind,source={(tmp_path / 'snap').resolve()},target=/src,readonly"]
    assert not any("/rules" in a for a in argv)
    assert argv[0] == "docker"
    assert argv[-3:] == ["example/tool:1.0", "--json", "/src"]


def test_spawn_uses_list_argv_no_shell_and_no_stderr_capture(tmp_path):
    fake = FakePopen(code=0)
    run_container(spec(tmp_path), make_settings(), popen=fake)
    argv, kwargs = fake.calls[0]
    assert isinstance(argv, list)
    assert kwargs.get("shell", False) is False
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_comma_in_source_path_is_rejected(tmp_path):
    fake = FakePopen(code=0)
    bad = tmp_path / "a,b"
    bad.mkdir()
    sp = ContainerSpec(image="i", args=[], src_dir=bad, rules_dir=None)
    with pytest.raises(ValueError):
        run_container(sp, make_settings(), popen=fake)
    assert fake.calls == []


def test_comma_in_rules_path_is_rejected(tmp_path):
    fake = FakePopen(code=0)
    bad = tmp_path / "r,ules"
    bad.mkdir()
    sp = ContainerSpec(image="i", args=[], src_dir=tmp_path, rules_dir=bad)
    with pytest.raises(ValueError):
        run_container(sp, make_settings(), popen=fake)
    assert fake.calls == []


def test_success_returns_raw_stdout_and_tool_exit_code(tmp_path):
    fake = FakePopen(code=1, chunks=[b'{"results": ', b"[1, 2]}"])
    result = run_container(spec(tmp_path), make_settings(), popen=fake)
    assert isinstance(result, ContainerResult)
    assert result.status == "ok"
    assert result.exit_code == 1
    assert result.stdout == b'{"results": [1, 2]}'
    assert result.duration_ms >= 0
    # Normal completion: no docker kill, no docker rm -f, no CLI kill.
    assert fake.cleanup_argvs == []
    assert fake.run_proc.kill_calls == 0


def test_docker_binary_missing_is_unavailable(tmp_path):
    def popen(argv, **kwargs):
        raise FileNotFoundError(2, "No such file", argv[0])

    result = run_container(spec(tmp_path), make_settings(), popen=popen)
    assert result.status == "unavailable"
    assert result.exit_code is None
    assert result.stdout == b""


def test_other_oserror_is_failed(tmp_path):
    def popen(argv, **kwargs):
        raise PermissionError(13, "denied")

    result = run_container(spec(tmp_path), make_settings(), popen=popen)
    assert result.status == "failed"
    assert result.exit_code is None


@pytest.mark.parametrize("code", [125, 126, 127])
def test_docker_level_exit_codes_are_unavailable(tmp_path, code, caplog):
    caplog.set_level(logging.DEBUG)
    fake = FakePopen(code=code)
    # Even if a stderr stream were present, it must never be read into the result.
    result = run_container(spec(tmp_path), make_settings(), popen=fake)
    assert result.status == "unavailable"
    assert result.exit_code == code
    assert STDERR_TEXT not in result.stdout
    assert "SECRET-STDERR-MARKER" not in repr(result)
    assert "SECRET-STDERR-MARKER" not in caplog.text


def test_stderr_never_in_result_or_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    class StderrPopen(FakePopen):
        def __call__(self, argv, **kwargs):
            proc = super().__call__(argv, **kwargs)
            proc.stderr = FakeStream(proc, [STDERR_TEXT], "eof")
            return proc

    fake = StderrPopen(code=125, chunks=[b"out"])
    result = run_container(spec(tmp_path), make_settings(), popen=fake)
    assert result.status == "unavailable"
    assert "SECRET-STDERR-MARKER" not in repr(result)
    assert "SECRET-STDERR-MARKER" not in caplog.text
    assert "125" in caplog.text


def test_never_exiting_container_times_out_and_is_killed(tmp_path):
    fake = FakePopen(exits=False, tail="block", chunks=[b"partial"])
    result = run_container(spec(tmp_path), make_settings(tool_timeout_seconds=1, docker_bin="dk"), popen=fake)
    assert result.status == "timeout"
    assert result.stdout == b""
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["dk", "kill", name], ["dk", "rm", "-f", name]]
    assert fake.run_proc.kill_calls >= 1
    assert result.duration_ms >= 1000


def test_output_over_cap_is_output_too_large_and_killed(tmp_path):
    fake = FakePopen(exits=False, tail="flood")
    result = run_container(spec(tmp_path), make_settings(tool_max_output_bytes=4096), popen=fake)
    assert result.status == "output_too_large"
    assert result.stdout == b""
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["docker", "kill", name], ["docker", "rm", "-f", name]]
    assert fake.run_proc.kill_calls >= 1


def test_output_exactly_at_cap_is_ok(tmp_path):
    fake = FakePopen(code=0, chunks=[b"a" * 2048, b"b" * 2048])
    result = run_container(spec(tmp_path), make_settings(tool_max_output_bytes=4096), popen=fake)
    assert result.status == "ok"
    assert len(result.stdout) == 4096


def test_kill_failure_is_ignored(tmp_path):
    class BrokenKill(FakePopen):
        def __call__(self, argv, **kwargs):
            if argv[1] == "kill":
                self.calls.append((list(argv), kwargs))
                self.run_proc.killed.set()
                raise OSError("daemon gone")
            return super().__call__(argv, **kwargs)

    fake = BrokenKill(exits=False, tail="flood")
    result = run_container(spec(tmp_path), make_settings(tool_max_output_bytes=1024), popen=fake)
    assert result.status == "output_too_large"
    name = fake.run_argv[4]
    # docker kill raised; docker rm -f is still attempted for the same container.
    assert fake.cleanup_argvs == [["docker", "kill", name], ["docker", "rm", "-f", name]]


def test_kill_timeout_is_followed_by_kill_and_reap_then_rm(tmp_path):
    killers = []

    class SlowKill(FakePopen):
        def __call__(self, argv, **kwargs):
            if argv[1] in ("kill", "rm"):
                self.calls.append((list(argv), kwargs))
                self.run_proc.killed.set()
                killer = HangingKiller()
                killers.append(killer)
                return killer
            return super().__call__(argv, **kwargs)

    fake = SlowKill(exits=False, tail="flood")
    result = run_container(spec(tmp_path), make_settings(tool_max_output_bytes=1024), popen=fake)
    assert result.status == "output_too_large"
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["docker", "kill", name], ["docker", "rm", "-f", name]]
    assert len(killers) == 2
    for killer in killers:
        kinds = [kind for kind, _ in killer.events]
        assert kinds == ["wait", "kill", "wait"]
        # Every wait is bounded.
        assert all(t is not None and t > 0 for kind, t in killer.events if kind == "wait")


def test_exception_in_poll_loop_cleans_up_and_propagates(tmp_path):
    class Boom(RuntimeError):
        pass

    class ExplodingPoll(FakePopen):
        def __call__(self, argv, **kwargs):
            proc = super().__call__(argv, **kwargs)
            if argv[1] == "run":
                def poll():
                    raise Boom("poll broke")
                proc.poll = poll
            return proc

    fake = ExplodingPoll(exits=False, tail="block")
    with pytest.raises(Boom):
        run_container(spec(tmp_path), make_settings(docker_bin="dk"), popen=fake)
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["dk", "kill", name], ["dk", "rm", "-f", name]]
    assert fake.run_proc.kill_calls >= 1
    assert fake.run_proc.stdout.closed


def test_keyboard_interrupt_in_loop_cleans_up_and_propagates(tmp_path):
    class InterruptingPoll(FakePopen):
        def __call__(self, argv, **kwargs):
            proc = super().__call__(argv, **kwargs)
            if argv[1] == "run":
                def poll():
                    raise KeyboardInterrupt
                proc.poll = poll
            return proc

    fake = InterruptingPoll(exits=False, tail="block")
    with pytest.raises(KeyboardInterrupt):
        run_container(spec(tmp_path), make_settings(), popen=fake)
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["docker", "kill", name], ["docker", "rm", "-f", name]]
    assert fake.run_proc.kill_calls >= 1


def test_reader_oserror_mid_stream_is_failed(tmp_path):
    class BrokenStream(FakeStream):
        def read(self, n=-1):
            if self.chunks:
                return self.chunks.pop(0)
            raise OSError("pipe broke")

    class BrokenRead(FakePopen):
        def __call__(self, argv, **kwargs):
            proc = super().__call__(argv, **kwargs)
            if argv[1] == "run":
                proc.stdout = BrokenStream(proc, [b'{"partial": '], "eof")
            return proc

    fake = BrokenRead(code=0)
    result = run_container(spec(tmp_path), make_settings(), popen=fake)
    assert result.status == "failed"
    assert result.stdout == b""
    name = fake.run_argv[4]
    assert fake.cleanup_argvs == [["docker", "kill", name], ["docker", "rm", "-f", name]]


def test_no_reader_threads_left_behind(tmp_path):
    before = {t.ident for t in threading.enumerate()}
    for behaviour in (
        dict(code=0, chunks=[b"x"]),
        dict(exits=False, tail="flood"),
        dict(exits=False, tail="block"),
    ):
        fake = FakePopen(**behaviour)
        run_container(
            spec(tmp_path),
            make_settings(tool_timeout_seconds=1, tool_max_output_bytes=2048),
            popen=fake,
        )
        assert fake.run_proc.stdout.closed
    leftover = [t for t in threading.enumerate() if t.ident not in before and t.is_alive()]
    assert leftover == []


def test_settings_defaults():
    s = make_settings()
    assert s.docker_bin == "docker"
    assert s.tools_enabled == ["semgrep", "gitleaks", "ruff"]
    assert s.semgrep_image == "semgrep/semgrep:1.99.0"
    assert s.gitleaks_image == "zricethezav/gitleaks:v8.21.2"
    assert s.ruff_image == "ghcr.io/astral-sh/ruff:0.8.4"
    assert s.tool_timeout_seconds == 180
    assert s.tools_total_budget_seconds == 600
    assert s.tool_memory == "1g"
    assert s.tool_cpus == "1.0"
    assert s.tool_pids_limit == 256
    assert s.tool_max_output_bytes == 20 * 1024 * 1024
    assert s.max_findings_per_tool == 500
    assert s.ruff_select == "E9,F63,F7,F82"
    assert s.extra_semgrep_rules_dir is None
    assert s.rules_dir == "rules"


def test_tools_enabled_env_is_json(monkeypatch):
    monkeypatch.setenv("TOOLS_ENABLED", '["ruff"]')
    assert make_settings().tools_enabled == ["ruff"]


def test_types_shapes():
    f = ToolFinding(
        tool="ruff", rule_id="F821", severity="high", title="t", description="d",
        path="a/b.py", start_line=1, end_line=2, snippet="x", why="w",
        suggested_fix=None, confidence="high",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        f.severity = "low"
    r = ToolRunResult(
        tool="ruff", status="ok", findings=[f], duration_ms=5, version="0.8.4",
        error=None, findings_total=1,
    )
    assert r.findings == [f]
    assert [x.name for x in dataclasses.fields(ContainerResult)] == [
        "status", "exit_code", "stdout", "duration_ms",
    ]
    assert [x.name for x in dataclasses.fields(ContainerSpec)] == [
        "image", "args", "src_dir", "rules_dir", "mask_files", "env", "standards_dir",
    ]
    assert ContainerSpec(image="i", args=[], src_dir=Path("."), rules_dir=None).mask_files == []
    assert ContainerSpec(image="i", args=[], src_dir=Path("."), rules_dir=None).env == {}


# --- mask mounts (empty file over e.g. /src/.gitleaksignore) ------------------------------

BACKEND = Path(__file__).resolve().parents[3]


def _masked(tmp_path, masks, rules=True):
    sp = spec(tmp_path, rules=rules)
    return dataclasses.replace(sp, mask_files=list(masks))


def _mounts(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--mount"]


def test_mask_mounts_follow_src_and_rules_before_image(tmp_path):
    fake = FakePopen(code=0)
    rules_root = tmp_path / "rulesroot"
    run_container(
        _masked(tmp_path, [".gitleaksignore", "sub/dir/.x"]),
        make_settings(rules_dir=str(rules_root)),
        popen=fake,
    )
    argv = fake.run_argv
    empty = (rules_root / "empty").resolve()
    assert _mounts(argv) == [
        f"type=bind,source={(tmp_path / 'snap').resolve()},target=/src,readonly",
        f"type=bind,source={(tmp_path / 'rules').resolve()},target=/rules,readonly",
        f"type=bind,source={empty},target=/src/.gitleaksignore,readonly",
        f"type=bind,source={empty},target=/src/sub/dir/.x,readonly",
    ]
    # Hardening intact and mounts sit between the tmpfs and the image.
    i = argv.index("--tmpfs")
    assert argv[:i] == [
        "docker", "run", "--rm", "--name", argv[4],
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", "1g",
        "--cpus", "1.0",
        "--user", "65534:65534",
        "--pull", "never",
    ]
    assert argv[i + 1] == "/tmp:rw,noexec,nosuid,size=256m"
    assert argv[i + 2 : i + 10 : 2] == ["--mount"] * 4
    assert argv[i + 10 :] == ["example/tool:1.0", "--json", "/src"]


def test_mask_without_rules_mount(tmp_path):
    fake = FakePopen(code=0)
    run_container(_masked(tmp_path, [".gitleaksignore"], rules=False), make_settings(), popen=fake)
    mounts = _mounts(fake.run_argv)
    assert len(mounts) == 2
    assert mounts[1].endswith(",target=/src/.gitleaksignore,readonly")


def test_relative_rules_dir_resolves_against_backend(tmp_path):
    fake = FakePopen(code=0)
    run_container(_masked(tmp_path, [".gitleaksignore"]), make_settings(), popen=fake)
    empty = (BACKEND / "rules" / "empty").resolve()
    assert _mounts(fake.run_argv)[-1] == (
        f"type=bind,source={empty},target=/src/.gitleaksignore,readonly"
    )


def test_repo_empty_mask_file_exists_and_is_empty():
    empty = BACKEND / "rules" / "empty"
    assert empty.is_file()
    assert empty.stat().st_size == 0


@pytest.mark.parametrize(
    "bad",
    [
        "", " ", ".", "./x", "..", "../x", "a/../b", "a/..", "/etc/passwd", "/src/x",
        "a//b", "a/", "a,b", "a,readonly=false", 'a"b', "a" + chr(10) + "b",
        "a" + chr(13) + "b", "a" + chr(0) + "b", "a" + chr(92) + "b", "C:/x", "C:x",
        None, 5,
    ],
)
def test_bad_mask_path_rejected_before_spawn(tmp_path, bad):
    fake = FakePopen(code=0)
    with pytest.raises(ValueError):
        run_container(_masked(tmp_path, [bad]), make_settings(), popen=fake)
    assert fake.calls == []


# --- environment variables (-e KEY=VALUE, e.g. HOME=/tmp for semgrep) ------------------------


def _with_env(tmp_path, env, masks=()):
    return dataclasses.replace(spec(tmp_path), env=dict(env), mask_files=list(masks))


def test_env_passed_after_mounts_before_image(tmp_path):
    fake = FakePopen(code=0)
    run_container(
        _with_env(tmp_path, {"HOME": "/tmp", "SEMGREP_X": "a b=c"}, masks=[".x"]),
        make_settings(),
        popen=fake,
    )
    argv = fake.run_argv
    i = argv.index("example/tool:1.0")
    assert argv[i - 4 : i] == ["-e", "HOME=/tmp", "-e", "SEMGREP_X=a b=c"]
    assert argv[i - 5].endswith(",target=/src/.x,readonly")
    assert argv[i + 1 :] == ["--json", "/src"]
    # Hardening prefix untouched.
    assert argv[5:24] == [
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "1g",
        "--cpus", "1.0", "--user", "65534:65534", "--pull", "never",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
    ]


def test_no_env_adds_no_flag(tmp_path):
    fake = FakePopen(code=0)
    run_container(spec(tmp_path), make_settings(), popen=fake)
    assert "-e" not in fake.run_argv
    assert "--env" not in fake.run_argv


@pytest.mark.parametrize(
    "key",
    [
        "", "A=B", "1A", "A B", "A-B", "A" + chr(0), "A" + chr(10), "A" + chr(13),
        "-e", None, 5,
    ],
)
def test_bad_env_key_rejected_before_spawn(tmp_path, key):
    fake = FakePopen(code=0)
    with pytest.raises(ValueError):
        run_container(_with_env(tmp_path, {key: "v"}), make_settings(), popen=fake)
    assert fake.calls == []


@pytest.mark.parametrize(
    "value", ["a" + chr(0) + "b", "a" + chr(10) + "b", "a" + chr(13) + "b", None, 5]
)
def test_bad_env_value_rejected_before_spawn(tmp_path, value):
    fake = FakePopen(code=0)
    with pytest.raises(ValueError):
        run_container(_with_env(tmp_path, {"HOME": value}), make_settings(), popen=fake)
    assert fake.calls == []


def test_empty_env_value_allowed(tmp_path):
    fake = FakePopen(code=0)
    run_container(_with_env(tmp_path, {"EMPTY": ""}), make_settings(), popen=fake)
    argv = fake.run_argv
    i = argv.index("example/tool:1.0")
    assert argv[i - 2 : i] == ["-e", "EMPTY="]
