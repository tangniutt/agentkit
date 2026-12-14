# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 2: the single Executor gate.

Worker output is untrusted by default, so *execution* is a policy decision, not a habit of
each call site. Every spawn that runs code influenced by a worker, a project, a configured
server or a model goes through :class:`Executor` with an immutable :class:`SpawnPolicy`.
The policy declares the kind, cwd, environment mode, the credential env NAMES injected (values
never enter argv and are registered with the redactor), the sandbox prefix, network, timeout,
stdio and kill-group behaviour. Illegal combinations raise the registered ``AK-EXEC-POLICY``
error *before* any process exists.

Only this module may call ``subprocess.Popen``/``run`` for policy-bearing work
(``tests/test_executor.py`` enforces that inventory). Trusted internal probes (git
rev-parse/diff/status, ``--version``, ``pip show``) stay outside the gate only through the
explicit allowlist kept in that test, with a one-line justification each.

The Claude Code / Qoder CLI isolation flags (``--setting-sources``, ``--settings``,
``--strict-mcp-config`` always) are produced here by :func:`cli_isolation`, as part of a
policy's argv, so a new backend cannot forget them: it never builds them and never spawns.
"""

from __future__ import annotations

import os
import re
import shlex
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .core import AKError
from .redact import redact_stream, register_secret

DEFAULT_TIMEOUT = 120.0
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

KINDS = ("worker", "check", "script", "mcp", "lsp", "supervisor", "trusted")
ENV_MODES = ("inherit", "explicit", "policy-temp-home")
ISOLATION_DECISIONS = ("bwrap", "policy", "off")
_STDIO = ("pipe", "devnull", "file")

ACTIVE: set = set()  # running Popen objects from execute(); the task watchdog kills their groups
_ACTIVE_JOBS: dict = {}


class RunInterrupted(KeyboardInterrupt):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _policy_error(what: str, why: str) -> AKError:
    return AKError(f"invalid execution policy: {what}", why,
                   "fix the spawn site; every policy-bearing spawn goes through agentkit/executor.py",
                   code="AK-EXEC-POLICY")


def cli_isolation(*, settings_json: str = "", mcp_config: Optional[Path] = None) -> tuple:
    """The isolation argv the Claude Code family CLI always gets (S4/S7, 2026-12-14).

    ``--setting-sources user`` plus an explicit ``--settings`` document means a worker-written
    project/local settings file can never steer the CLI; ``--strict-mcp-config`` is always
    present, so ambient (platform/user) MCP servers never load even when no server was granted;
    ``--mcp-config`` points at the private granted-servers file when there is one."""
    flags = ["--setting-sources", "user", "--settings", str(settings_json), "--strict-mcp-config"]
    if mcp_config is not None:
        flags += ["--mcp-config", str(mcp_config)]
    return tuple(flags)


def _literal(argv: Sequence[str]) -> tuple:
    return tuple(str(x) for x in argv)


@dataclass(frozen=True)
class SpawnPolicy:
    """One declared execution. Immutable: build it, then the Executor is the only actor.

    ``credentials`` holds ``(env_name, value)`` pairs; a value is injected into the child
    environment only, is registered with the redactor, and may not appear anywhere in argv,
    the shell command, the sandbox prefix or the explicit env table (validated below).

    ``network`` is the declared connectivity. It is informational: the bubblewrap prefix built
    by :func:`agentkit.sandbox.wrap` is what actually enforces it, and the gate refuses a
    ``sandbox_mode='bwrap'`` prefix that would not carry ``--share-net`` when network is on."""

    kind: str
    argv: tuple = ()
    shell_command: Optional[str] = None
    cwd: Optional[Path] = None

    env_mode: str = "inherit"
    env: tuple = ()            # (name, value) overrides, or the whole environment for non-inherit
    env_remove: tuple = ()
    credentials: tuple = ()    # (name, value)

    sandbox_prefix: tuple = ()
    sandbox_mode: Optional[str] = None
    network: bool = True

    timeout: Optional[float] = None
    stdin: str = "devnull"
    stdin_text: Optional[bytes] = None
    stdout: str = "pipe"
    stderr: str = "pipe"
    stdout_path: Optional[Path] = None
    stderr_path: Optional[Path] = None
    log_mode: str = "wb"
    stdout_handle: Any = None
    stderr_handle: Any = None

    kill_group: bool = True
    windows_job: bool = True   # create the kill-on-close job on Windows (posix ignores it)
    creationflags: int = 0     # Windows-only creation flags, for a supervisor that must detach
    close_fds: bool = True
    pass_fds: tuple = ()

    cli_isolation: tuple = ()                  # argv produced by the gate, never by a backend
    isolation_decision: Optional[str] = None   # checks only: bwrap | policy | off
    log_dir: Optional[Path] = None             # execute(): where run-*.log files go
    on_start: Optional[Callable[[], None]] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", _literal(self.argv))
        object.__setattr__(self, "sandbox_prefix", _literal(self.sandbox_prefix))
        object.__setattr__(self, "cli_isolation", _literal(self.cli_isolation))
        object.__setattr__(self, "env", tuple((str(k), str(v)) for k, v in dict(self.env or ()).items()))
        object.__setattr__(self, "env_remove", tuple(str(k) for k in self.env_remove or ()))
        object.__setattr__(self, "credentials", tuple((str(k), str(v)) for k, v in self.credentials or ()))
        object.__setattr__(self, "pass_fds", tuple(int(fd) for fd in self.pass_fds or ()))
        if self.cwd is not None:
            object.__setattr__(self, "cwd", Path(self.cwd))
        for name in ("stdout_path", "stderr_path", "log_dir"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, Path(value))
        self._validate()

    def _validate(self) -> None:
        if self.kind not in KINDS:
            raise _policy_error(f"unknown kind {self.kind!r}", f"kinds are {', '.join(KINDS)}")
        if not self.argv and not self.shell_command:
            raise _policy_error("nothing to execute", "declare argv or shell_command")
        if self.argv and self.shell_command:
            raise _policy_error("argv and shell_command are both set",
                                "a policy executes either an argv array or a shell command")
        if self.shell_command is not None and not isinstance(self.shell_command, str):
            raise _policy_error("shell_command must be a string", f"got {type(self.shell_command).__name__}")
        if self.stdin not in _STDIO or self.stdout not in _STDIO or self.stderr not in _STDIO:
            raise _policy_error("bad stdio mode", f"stdin/stdout/stderr are one of {', '.join(_STDIO)}")
        if self.stdin_text is not None and self.stdin != "pipe":
            raise _policy_error("stdin_text without stdin='pipe'", "the child could never read it")
        if self.stdin_text is not None and not isinstance(self.stdin_text, bytes):
            raise _policy_error("stdin_text must be bytes", f"got {type(self.stdin_text).__name__}")
        if (self.stdout == "file") != (self.stdout_path is not None or self.stdout_handle is not None):
            raise _policy_error("stdout='file' needs stdout_path or stdout_handle",
                                "declare where the output goes")
        if (self.stderr == "file") != (self.stderr_path is not None or self.stderr_handle is not None):
            raise _policy_error("stderr='file' needs stderr_path or stderr_handle",
                                "declare where the output goes")
        if self.stdout_path is not None and self.stdout_handle is not None:
            raise _policy_error("stdout_path and stdout_handle are both set", "pick one destination")
        if self.stderr_path is not None and self.stderr_handle is not None:
            raise _policy_error("stderr_path and stderr_handle are both set", "pick one destination")
        if self.log_mode not in ("wb", "ab"):
            raise _policy_error("bad log_mode", "logs are opened 'wb' or 'ab'")
        if self.env_mode not in ENV_MODES:
            raise _policy_error(f"unknown env_mode {self.env_mode!r}", f"modes are {', '.join(ENV_MODES)}")
        if self.timeout is not None and not self.timeout > 0:
            raise _policy_error("timeout must be positive", f"got {self.timeout!r}")
        if self.kind == "script" and self.env_mode != "explicit":
            raise _policy_error("script kind without an explicit environment",
                                "worker-authored scripts never inherit the manager environment")
        if self.kind == "check":
            if self.isolation_decision not in ISOLATION_DECISIONS:
                raise _policy_error("check kind without isolation decision",
                                    "declare bwrap, policy or off before any check runs")
            if self.isolation_decision == "bwrap" and not self.sandbox_prefix:
                raise _policy_error("check declared bwrap without a sandbox prefix",
                                    "compute the bubblewrap prefix or declare 'off'")
            if self.isolation_decision == "policy" and self.env_mode != "policy-temp-home":
                raise _policy_error("check declared policy isolation without a temp HOME",
                                    "use executor.policy_temp_home() so checks stay out of the real home")
            if self.isolation_decision == "off" and self.env_mode == "policy-temp-home":
                raise _policy_error("check declared 'off' with a policy temp HOME",
                                    "policy isolation and no isolation are different decisions")
        if self.env_mode == "policy-temp-home":
            home = dict(self.env).get("HOME")
            if not home:
                raise _policy_error("policy-temp-home without HOME", "point HOME at the throwaway directory")
            tmp = str(Path(tempfile.gettempdir()).resolve())
            if not str(Path(home)).startswith(tmp) or Path(home) == Path.home():
                raise _policy_error("policy-temp-home HOME is not a throwaway directory",
                                    f"HOME={home!r} must live under {tmp}")
        if self.sandbox_prefix and self.sandbox_mode != "bwrap":
            raise _policy_error("sandbox prefix without sandbox_mode='bwrap'", "declare the jail mode")
        if self.sandbox_mode == "bwrap" and not self.sandbox_prefix:
            raise _policy_error("sandbox_mode='bwrap' without a prefix", "build it with agentkit.sandbox")
        if self.sandbox_mode == "bwrap" and self.network and "--share-net" not in self.sandbox_prefix:
            raise _policy_error("network=True but the jail does not share the network",
                                "rebuild the prefix with agentkit.sandbox.wrap(network=True)")
        if self.pass_fds and not self.close_fds:
            raise _policy_error("pass_fds with close_fds=False", "only explicit fds are inherited")
        for name, value in self.credentials:
            if not _ENV_NAME.match(name):
                raise _policy_error(f"bad credential env name {name!r}", "it must be a plain env variable name")
            if not value:
                raise _policy_error(f"empty credential value for {name}", "drop the pair instead")
        # A credential value must never reach an argv-shaped surface: argv, the shell command,
        # the sandbox prefix or the isolation flags. All of those land in ps output, event logs
        # and error reports; the child environment is the only place a value is allowed.
        exposed = [*self.argv, *self.sandbox_prefix, *self.cli_isolation]
        if self.shell_command:
            exposed.append(self.shell_command)
        for _name, value in self.credentials:
            if any(value in item for item in exposed):
                raise _policy_error("credential value would be exposed",
                                    "credential values travel only in the child environment, never argv")
        if self.kind != "worker" and self.cli_isolation:
            raise _policy_error("cli_isolation on a non-worker policy", "only worker CLIs get isolation flags")
        if self.cli_isolation:
            # A Claude-Code-family CLI either gets the complete isolation set or none at all:
            # a partial set looks safe while silently loading project settings or ambient MCP
            # servers. Removing any one flag from the policy output must fail here.
            flags = list(self.cli_isolation)
            if "--setting-sources" not in flags:
                raise _policy_error("--setting-sources missing from a CLI isolation policy",
                                    "use executor.cli_isolation(); project/local settings must never load")
            sources = flags.index("--setting-sources") + 1
            if sources >= len(flags) or flags[sources] != "user":
                raise _policy_error("--setting-sources must be 'user'", "project/local settings never load")
            if "--settings" not in flags or flags.index("--settings") + 1 >= len(flags):
                raise _policy_error("--settings missing from a CLI isolation policy",
                                    "the explicit settings document is part of the isolation")
            if "--strict-mcp-config" not in flags:
                raise _policy_error("--strict-mcp-config missing from a CLI isolation policy",
                                    "without it ambient user/platform MCP servers load (2026-12-14)")
            if "--mcp-config" in flags and flags.index("--mcp-config") + 1 >= len(flags):
                raise _policy_error("--mcp-config without a path", "point it at the private granted-servers file")

    # ------------------------------------------------------------------ views
    def command(self) -> list[str]:
        """The argv actually spawned: sandbox prefix, argv, then gate-owned isolation flags."""
        return [*self.sandbox_prefix, *self.argv, *self.cli_isolation]

    def shell(self) -> str:
        """The shell command line actually spawned (prefix and isolation flags quoted in)."""
        parts = [*self.sandbox_prefix, *self.cli_isolation]
        if parts:
            return shlex.join([*parts, "/bin/sh", "-c", self.shell_command or ""])
        return self.shell_command or ""

    def environment(self) -> dict:
        if self.env_mode == "inherit":
            env = dict(os.environ)
            env.update(dict(self.env))
        else:
            env = dict(self.env)
        for name in self.env_remove:
            env.pop(name, None)
        for name, value in self.credentials:
            env[name] = value
            register_secret(value)
        return env


def policy_temp_home(base: Optional[Mapping[str, str]] = None) -> tuple[dict, Path]:
    """S2: a check environment whose HOME/XDG point at a fresh throwaway directory."""
    temp_home = Path(tempfile.mkdtemp(prefix="agentkit-check-home-"))
    env = dict(os.environ if base is None else base)
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        env.pop(key, None)
    env.update({"HOME": str(temp_home), "USERPROFILE": str(temp_home),
                "XDG_CONFIG_HOME": str(temp_home / ".config"),
                "XDG_DATA_HOME": str(temp_home / ".local" / "share"),
                "XDG_CACHE_HOME": str(temp_home / ".cache"),
                "XDG_STATE_HOME": str(temp_home / ".local" / "state")})
    return env, temp_home


def is_policy_environment(env: Optional[Mapping[str, str]]) -> bool:
    """True when ``env`` is the temp-HOME environment :func:`policy_temp_home` builds."""
    home = Path(str((env or {}).get("HOME") or "")).name
    return home.startswith("agentkit-check-home-")



class Executor:
    """The only actor that spawns policy-bearing processes."""

    @staticmethod
    def _stdio(policy: SpawnPolicy, stream: str, path: Optional[Path], handle: Any) -> Any:
        if stream == "pipe":
            return subprocess.PIPE
        if stream == "devnull":
            return subprocess.DEVNULL
        return handle if handle is not None else path

    @staticmethod
    def _open_logs(policy: SpawnPolicy) -> list:
        opened = []
        for name in ("stdout", "stderr"):
            path = getattr(policy, f"{name}_path")
            handle = getattr(policy, f"{name}_handle")
            if path is not None and handle is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(path, policy.log_mode)
                object.__setattr__(policy, f"{name}_handle", handle)
                opened.append(handle)
        return opened

    def spawn(self, policy: SpawnPolicy) -> subprocess.Popen:
        """Build env/argv/stdio from the policy and create exactly one child process."""
        if not isinstance(policy, SpawnPolicy):
            raise _policy_error("not a SpawnPolicy", f"got {type(policy).__name__}")
        env = policy.environment()
        opened = self._open_logs(policy)
        kwargs: dict = {
            "cwd": str(policy.cwd) if policy.cwd is not None else None,
            "stdin": self._stdio(policy, policy.stdin, None, None),
            "stdout": self._stdio(policy, policy.stdout, policy.stdout_path, policy.stdout_handle),
            "stderr": self._stdio(policy, policy.stderr, policy.stderr_path, policy.stderr_handle),
            "env": env,
            "close_fds": policy.close_fds,
        }
        if policy.pass_fds:
            kwargs["pass_fds"] = policy.pass_fds
        if policy.kill_group:
            if os.name == "posix":
                kwargs["start_new_session"] = True
            else:
                kwargs["creationflags"] = policy.creationflags or getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        elif policy.creationflags:
            kwargs["creationflags"] = policy.creationflags
        command: Any
        if policy.shell_command is not None:
            command = policy.shell()
            if os.name == "nt" and not re.search(r"[A-Za-z]:[\\/]", command):
                import shutil

                bash = shutil.which("bash")
                if bash:
                    command = [bash, "-c", command]
                else:
                    kwargs["shell"] = True
            else:
                kwargs["shell"] = True
        else:
            command = policy.command()
        try:
            proc = subprocess.Popen(command, **kwargs)
        except BaseException:
            for handle in opened:
                try:
                    handle.close()
                except OSError:
                    pass
            raise
        if policy.kill_group and policy.windows_job and os.name == "nt":
            try:
                _ACTIVE_JOBS[proc] = _windows_job(proc)
            except OSError:
                pass
        if policy.stdin == "pipe" and policy.stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(policy.stdin_text)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        if policy.on_start is not None:
            policy.on_start()
        return proc

    def capture(self, policy: SpawnPolicy) -> subprocess.CompletedProcess:
        """One-shot text capture with a timeout; raises subprocess.TimeoutExpired as before."""
        kwargs: dict = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
                        "cwd": str(policy.cwd) if policy.cwd is not None else None,
                        "env": policy.environment()}
        if policy.timeout is not None:
            kwargs["timeout"] = policy.timeout
        command: Any = policy.shell() if policy.shell_command is not None else policy.command()
        if policy.shell_command is not None:
            kwargs["shell"] = True
        return subprocess.run(command, **kwargs)

    def execute(self, policy: SpawnPolicy) -> dict:
        """Run a shell command; stdout/stderr go to files (no pipe deadlocks). Raw facts back."""
        if policy.kind != "check" and policy.shell_command is None:
            raise _policy_error("execute() needs a shell command", "use spawn() for an argv array")
        log_dir = policy.log_dir or Path(tempfile.mkdtemp(prefix="agentkit-run-"))
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        out_p = log_dir / f"run-{stamp}.stdout.log"
        err_p = log_dir / f"run-{stamp}.stderr.log"
        t0 = time.monotonic()
        timed_out = False
        with open(out_p, "wb") as fo, open(err_p, "wb") as fe:
            local = SpawnPolicy(kind=policy.kind, shell_command=policy.shell_command, cwd=policy.cwd,
                                env_mode=policy.env_mode, env=policy.env, env_remove=policy.env_remove,
                                credentials=policy.credentials, sandbox_prefix=policy.sandbox_prefix,
                                sandbox_mode=policy.sandbox_mode, network=policy.network,
                                stdout="file", stderr="file", stdout_handle=fo, stderr_handle=fe,
                                kill_group=True, windows_job=False,
                                isolation_decision=policy.isolation_decision,
                                cli_isolation=(), on_start=None)
            proc = self.spawn(local)
            ACTIVE.add(proc)
            if policy.on_start is not None:
                policy.on_start()
            try:
                proc.wait(timeout=policy.timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc)
                proc.wait()
            except KeyboardInterrupt as e:
                proc._agentkit_interrupt = getattr(e, "reason", "SIGINT")
                _kill_group(proc)
                proc.wait()
            else:
                # leader exited: reap any background children left in its group/job
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                else:
                    _kill_group(proc)
            finally:
                ACTIVE.discard(proc)
                if os.name == "nt":
                    _close_windows_job(proc)
        dur = time.monotonic() - t0
        for p in (out_p, err_p):
            _redact_file(p)
        reason = getattr(proc, "_agentkit_interrupt", None)
        if reason:
            raise RunInterrupted(reason)
        return {"exit_code": proc.returncode, "timed_out": timed_out, "duration_s": round(dur, 2),
                "stdout_log": out_p, "stderr_log": err_p}


EXECUTOR = Executor()


# -------------------------------------------------------------------- process groups


def _windows_job(proc: subprocess.Popen):
    import ctypes

    kernel = ctypes.windll.kernel32
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise OSError("CreateJobObjectW failed")

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS)]

    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel.CloseHandle(job)
        raise OSError("SetInformationJobObject failed")
    if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
        kernel.CloseHandle(job)
        raise OSError("AssignProcessToJobObject failed")
    return job


def _close_windows_job(proc: subprocess.Popen):
    import ctypes

    job = _ACTIVE_JOBS.pop(proc, None)
    if job:
        ctypes.windll.kernel32.CloseHandle(job)


def kill_active(reason=None):
    for proc in list(ACTIVE):
        if reason and not getattr(proc, "_agentkit_interrupt", None):
            proc._agentkit_interrupt = reason
        try:
            _kill_group(proc)
        except Exception:
            pass


def _kill_group(proc: subprocess.Popen):
    if os.name != "posix":
        job = _ACTIVE_JOBS.get(proc)
        if job:
            import ctypes

            ctypes.windll.kernel32.TerminateJobObject(job, 1)
        else:
            proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=2)
            # leader gone; still SIGKILL the group to catch stragglers
        except subprocess.TimeoutExpired:
            continue
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _redact_file(p: Path):
    try:
        src = p.open("rb")
    except OSError:
        return
    try:
        fd, name = tempfile.mkstemp(prefix=f".{p.name}.", dir=p.parent)
    except OSError:
        src.close()
        raise
    tmp = Path(name)
    try:
        with src, os.fdopen(fd, "wb") as dst:
            changed = redact_stream(src, dst)
        if changed:
            os.chmod(tmp, stat.S_IMODE(p.stat().st_mode))
            os.replace(tmp, p)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


__all__ = ["ACTIVE", "EXECUTOR", "Executor", "KINDS", "RunInterrupted", "SpawnPolicy", "cli_isolation",
           "is_policy_environment", "kill_active", "policy_temp_home"]
