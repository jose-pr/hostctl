"""Fake and live provider factories used by the conformance battery."""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import stat as _stat

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from hostctl.host._info import HostInfo
from pathapi import Path as HostPath
from hostctl.transports.local._host import LocalHost
from hostctl.shell._grammar import starts_direct_command
from hostctl.transports.local._executor import LocalExecutor
from hostctl.shell import POSIX_SHELL, POWERSHELL
import pytest

from .path_fakes import (
    LocalQGATransport,
    LocalSFTPBackend,
    WinRMFilesystemRunner,
)

_POWERSHELL_LITERAL = re.compile(r"'(?:''|[^'])*'")


def _direct_powershell_argv(command: str):
    """Decode the simple structured invocation emitted by PowerShellFlavour."""

    marker = " -Command "
    if marker not in command:
        return None
    script = command.rsplit(marker, 1)[1].strip()
    if len(script) >= 2 and script[0] == script[-1] == '"':
        script = script[1:-1]
    if not script.startswith("& ") or not script.endswith("; exit $LASTEXITCODE"):
        return None
    values = [
        match.group(0)[1:-1].replace("''", "'")
        for match in _POWERSHELL_LITERAL.finditer(script)
    ]
    return values or None


def _rfc3339_nano(seconds: float) -> str:
    """Go's `time.RFC3339Nano`, as Docker's Engine API sends it.

    Trailing zeros in the fraction are trimmed, which is why the digit count
    varies between 0 and 9 -- and why `datetime.fromisoformat` alone cannot
    parse it before Python 3.11.
    """
    import datetime

    moment = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    fraction = f"{moment.microsecond:06d}000".rstrip("0")
    stamp = moment.strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{fraction}Z" if fraction else f"{stamp}Z"


def _go_file_mode(st_mode: int) -> int:
    """Convert a POSIX st_mode to Go's os.FileMode, as Docker reports it.

    Permission bits stay in the low nine; the type moves to Go's high bits.
    This is the inverse of container_path._posix_mode, and it is what keeps
    this fake honest: the engine never sends a POSIX mode.
    """
    mode = _stat.S_IMODE(st_mode) & 0o777
    if st_mode & _stat.S_ISUID:
        mode |= 1 << 23
    if st_mode & _stat.S_ISGID:
        mode |= 1 << 22
    if st_mode & _stat.S_ISVTX:
        mode |= 1 << 20
    if _stat.S_ISDIR(st_mode):
        mode |= 1 << 31
    elif _stat.S_ISLNK(st_mode):
        mode |= 1 << 27
    elif _stat.S_ISCHR(st_mode):
        mode |= (1 << 26) | (1 << 21)
    elif _stat.S_ISBLK(st_mode):
        mode |= 1 << 26
    elif _stat.S_ISFIFO(st_mode):
        mode |= 1 << 25
    elif _stat.S_ISSOCK(st_mode):
        mode |= 1 << 24
    return mode


class _FakeTransport:
    """Deterministic session/client stand-in used by every fake host.

    It deliberately owns lifecycle state and dispatches through a local
    executor, so contract tests exercise a transport boundary without
    requiring SSH, WinRM, Docker, QGA, or a serial device in CI.
    """

    def __init__(self, name: str, executor: LocalExecutor) -> None:
        self.name = name
        self.executor = executor
        self.connected = False

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def execute(self, command, *args, **options):
        self.connect()
        return self.executor(command, *args, **options)


class _PopenWriter:
    """asyncssh-shaped stdin over a local pipe.

    Deliberately as strict as asyncssh: an unencoded channel does
    `bytearray(data)` on a `str` and raises `TypeError`. Encoding here
    instead made the double kinder than the real thing, which is why the
    documented `with host.shell as session: session.send("...")` shorthand
    passed the conformance battery while raising over a real connection.
    """

    def __init__(self, pipe, encoding=None):
        self._pipe = pipe
        self._encoding = encoding

    def write(self, data):
        if isinstance(data, str):
            if self._encoding is None:
                raise TypeError("string argument without an encoding")
            data = data.encode(self._encoding)
        self._pipe.write(data)

    async def drain(self):
        self._pipe.flush()

    def write_eof(self):
        self._pipe.close()


class _PopenReader:
    """asyncssh-shaped stdout/stderr over a local pipe."""

    def __init__(self, pipe):
        self._pipe = pipe

    async def read(self, size=-1):
        if size is None or size < 0:
            return self._pipe.read()
        return self._pipe.read(size)


def _kill_tree(popen):
    """Kill the child and its descendants, best effort."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(popen.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        popen.kill()
    except OSError:
        pass


def _run_like_a_channel(
    invocation, *, shell, check, env, timeout, encoding, errors, input
):
    """Run a command the way an SSH channel ends one.

    `subprocess.run(timeout=)` kills only the direct child and then drains
    the pipes -- which a grandchild still holds, so a 2s deadline waited 32s
    for a 30s sleep. AsyncSSH does not do that: a cancelled request closes
    the channel and abandons whatever is still writing to it. Draining here
    made the double slower AND more forgiving than the transport it stands
    in for, which is the wrong direction in both.
    """
    popen = subprocess.Popen(
        invocation,
        shell=shell,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        encoding=encoding,
        errors=errors,
        text=encoding is not None,
    )
    try:
        stdout, stderr = popen.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(popen)
        # Killing it is not reaping it. `_kill_tree` ends the process but
        # leaves this `Popen` unwaited with its stdout and stderr still
        # open, so the collector later reports `ResourceWarning: subprocess
        # N is still running` and two unclosed files -- against whatever
        # test happens to run next, which is how this read as an unrelated
        # failure. Windows GC timing hid it entirely.
        for pipe in (popen.stdin, popen.stdout, popen.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass
        try:
            popen.wait(timeout=5)
        except Exception:
            pass
        empty = "" if encoding is not None else b""
        raise subprocess.TimeoutExpired(
            invocation, timeout, output=empty, stderr=empty
        ) from None
    if check and popen.returncode:
        raise subprocess.CalledProcessError(
            popen.returncode, invocation, stdout, stderr
        )
    return subprocess.CompletedProcess(invocation, popen.returncode, stdout, stderr)


class _FakeSSHChannel:
    """AsyncSSH ``create_process`` stand-in backed by a local subprocess.

    This is a real bidirectional byte channel, so ``SSHProcess`` -- the
    production adapter, driven through hostctl's real ``_async`` bridge --
    is genuinely exercised.  The child is a local shell; nothing here opens a
    socket, resolves a name, or reaches the network.
    """

    def __init__(self, command):
        # The Windows fake speaks PowerShell, because `FakeSSHHost` renders
        # with the PowerShell flavour there. Running that text through
        # `cmd.exe` was a double narrower than reality: it silently accepted
        # a script no real target would have run, and reported a status for
        # a shell that never saw the command.
        argv = (
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
            if os.name == "nt"
            else ["/bin/sh", "-c", command]
        )
        self._popen = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.stdin = _PopenWriter(self._popen.stdin)
        self.stdout = _PopenReader(self._popen.stdout)
        self.stderr = _PopenReader(self._popen.stderr)

    @property
    def returncode(self):
        return self._popen.returncode

    def change_terminal_size(self, width, height, pixwidth, pixheight):
        # A pipe has no window size; accepting the resize matches what a
        # real channel does when no PTY was requested.
        return None

    def close(self):
        for pipe in (self._popen.stdin, self._popen.stdout, self._popen.stderr):
            try:
                pipe.close()
            except Exception:
                pass
        # And END the child, as closing a real channel does. Nothing reaped
        # it before, so every `spawn` test left a live subprocess behind and
        # a `ResourceWarning` with it -- which is also why the suite could
        # not turn warnings into errors.
        if self._popen.poll() is None:
            try:
                self._popen.terminate()
            except OSError:
                pass
        try:
            self._popen.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._popen.kill()
            self._popen.wait(timeout=5)

    def kill(self):
        self._popen.kill()

    def terminate(self):
        self._popen.terminate()

    async def wait(self, check=False, timeout=None):
        """Drain into the result, as asyncssh's own `wait()` does.

        `SSHClientProcess.wait()` calls `communicate()` and *clears* the
        channel's receive buffers into the returned object. A fake that
        reported only a return code hid the fact that hostctl was discarding
        that output.
        """
        returncode = self._popen.wait(timeout=timeout)
        collected = {}
        for name in ("stdout", "stderr"):
            pipe = getattr(self._popen, name, None)
            try:
                collected[name] = pipe.read() if pipe is not None else b""
            except (ValueError, OSError):
                collected[name] = b""
        return type(
            "Completed",
            (),
            {
                "returncode": returncode,
                "stdout": collected["stdout"],
                "stderr": collected["stderr"],
            },
        )()

    async def wait_closed(self):
        # The call production makes second, and the one a real channel uses
        # to settle. Reaping here as well keeps a caller that closes without
        # waiting from leaving a zombie behind.
        if self._popen.poll() is not None:
            self._popen.wait()
        return None


class FakeSSHSession(_FakeTransport):
    def is_closed(self):
        return not self.connected

    async def wait_closed(self):
        return None

    async def create_process(self, command, **options):
        """Back both `spawn()` and `run()`, as asyncssh's own does.

        `run()` is `create_process()` followed by `process.wait()`, so the
        production run path arrives here too. The two are told apart by the
        options: the run path redirects (`stdout`), the spawn path does not.
        """
        self.connect()
        if "stdout" in options:
            return _FakeSSHRunProcess(command, options)
        return _FakeSSHChannel(command)

    async def run(self, command, **options):
        """Kept for direct callers; production goes through create_process."""
        process = await self.create_process(command, **options)
        return await process.wait(
            check=options.get("check", False), timeout=options.get("timeout")
        )


class _FakeSSHRunProcess:
    """A one-shot process whose `wait()` runs the command and collects output."""

    def __init__(self, command, options):
        self._command = command
        self._options = options
        self.terminated = False
        self.closed = False

    def terminate(self):
        self.terminated = True

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None

    async def wait(self, check=False, timeout=None):
        command, options = self._command, self._options
        # AsyncSSH hands the target ONE finalized command line, so the fake
        # passes it through unchanged on both platforms. The real platform
        # differences are the direct-argv branch just below and
        # `shell=os.name != "nt"` at the call itself.
        invocation = command
        if os.name == "nt" and command.startswith("& "):
            # A PowerShell login shell parses a line that starts with the call
            # operator; CreateProcess would not.
            invocation = ["powershell.exe", "-NoProfile", "-NonInteractive"]
            invocation += ["-Command", command]
        encoding = options.get("encoding")
        stdin = options.get("stdin")
        input_value = stdin.read() if hasattr(stdin, "read") else None
        if os.name == "nt" and (bool(input_value) or timeout is not None):
            # AsyncSSH gives the target one finalized command line. Passing it
            # to CreateProcess emulates the same single PowerShell layer;
            # wrapping it in another would expand $env before the script sees it.
            direct = _direct_powershell_argv(command)
            if direct is not None:
                invocation = direct
        if encoding is not None and isinstance(input_value, bytes):
            input_value = input_value.decode(
                encoding,
                options.get("errors") or "strict",
            )
        result = _run_like_a_channel(
            invocation,
            shell=os.name != "nt",
            check=check,
            env=options.get("env"),
            timeout=timeout,
            encoding=encoding,
            errors=options.get("errors"),
            input=input_value,
        )
        return type(
            "Result",
            (),
            {
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
        )()


class LocalWinRSProtocol:
    """pywinrm's `Protocol` with the WinRS hop replaced by a local process.

    The far end is not available here, so the hop is emulated: the command
    must be started without cmd.exe and with a stdin that is not a console,
    which is what the stdin session asks of a real server.
    """

    def __init__(self):
        self.largest_send = 0
        self._processes = {}

    def open_shell(self, *args, **kwargs):
        return "shell"

    def run_command(
        self,
        shell,
        command,
        arguments=(),
        console_mode_stdin=True,
        skip_cmd_shell=False,
    ):
        assert skip_cmd_shell is True
        assert console_mode_stdin is False
        assert command == "powershell.exe"
        executable = "powershell.exe" if os.name == "nt" else shutil.which("pwsh")
        if not executable:
            raise NotImplementedError("PowerShell is unavailable for fake WinRM")
        # WinRS joins the arguments with spaces and quotes nothing; so does this.
        line = " ".join([executable, *arguments])
        process = subprocess.Popen(
            line if os.name == "nt" else shlex.split(line),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        command_id = "command-%d" % len(self._processes)
        self._processes[command_id] = process
        return command_id

    def send_command_input(self, shell, command_id, stdin_input, end=False):
        assert isinstance(stdin_input, bytes)
        self.largest_send = max(self.largest_send, len(stdin_input))
        process = self._processes[command_id]
        process.stdin.write(stdin_input)
        if end:
            process.stdin.close()

    def get_command_output_raw(self, shell, command_id):
        """One Receive, which a server answers with a fault when the command
        prints nothing within its operation timeout (here 0.2 s)."""
        from winrm.exceptions import WinRMOperationTimeoutError

        process = self._processes[command_id]
        try:
            out, err = process.communicate(timeout=0.2)
        except subprocess.TimeoutExpired:
            raise WinRMOperationTimeoutError() from None
        return out, err, process.returncode, True

    def cleanup_command(self, shell, command_id):
        process = self._processes.pop(command_id, None)
        if process is not None:
            _reap(process)

    def close_shell(self, shell):
        # A real server ends whatever the shell still runs.
        while self._processes:
            _reap(self._processes.popitem()[1])


def _reap(process: subprocess.Popen) -> None:
    """End `process` if it still runs, close its pipes and wait for it.

    The whole tree, as a WinRS shell's job object ends: a surviving child
    holds the pipes, and closing them would wait for it.
    """
    if process.poll() is None:
        _kill_tree(process)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    process.wait()


class _ExecResult:
    def __init__(self, result, *, demux=True):
        self.exit_code = result.returncode
        stdout = result.stdout or b""
        stderr = result.stderr or b""
        # The SDK returns a 2-tuple only for `demux=True`; with `demux=False`
        # it returns one concatenated bytestring. Answering a tuple either
        # way meant the conformance battery never ran the executor's
        # merge-stderr branch at all -- `stderr=subprocess.STDOUT` went
        # through the demultiplexed path, which is not what a real engine
        # sends.
        self.output = (stdout, stderr) if demux else stdout + stderr


class _FakeDockerContainer:
    id = "fake-container"

    def __init__(self):
        self.attrs = {
            "Platform": "windows" if os.name == "nt" else "linux",
            "Architecture": "x86_64",
            "State": {"Running": True},
        }

    def reload(self):
        return None

    def exec_run(self, command, **options):
        env = options.get("environment")
        cwd = options.get("workdir")
        return _ExecResult(
            LocalExecutor()(
                command[0],
                *command[1:],
                env=env,
                cwd=cwd,
                capture_output=True,
                check=False,
            ),
            demux=bool(options.get("demux", False)),
        )

    def get_archive(self, path):
        def stream():
            # Built when it is read, as an engine sends it: `stat()` closes it
            # unread, and `path` may be the root of the machine's own disk.
            archived = io.BytesIO()
            with tarfile.open(fileobj=archived, mode="w") as archive:
                archive.add(path, arcname=os.path.basename(path) or ".")
            yield archived.getvalue()

        value = os.lstat(path)
        metadata = {
            "name": os.path.basename(path),
            "size": value.st_size,
            # A real engine sends Go's os.FileMode here, not a POSIX st_mode.
            # Sending the POSIX one made this fake kinder than Docker and hid
            # a bug where every ordinary file reported is_file() False.
            "mode": _go_file_mode(value.st_mode),
            # A real engine marshals this as Go's time.RFC3339Nano -- a
            # string with up to 9 fractional digits -- not an int. Sending an
            # int exercised a branch production never takes, and left the one
            # it always takes covered by nothing.
            "mtime": _rfc3339_nano(value.st_mtime),
            "linkTarget": os.readlink(path) if os.path.islink(path) else "",
        }
        return stream(), metadata

    def put_archive(self, path, data):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r") as archive:
            # Python 3.14 defaults extractall() to filter='data', which
            # rejects symlink members whose target is absolute.  Real Docker
            # accepts them -- absolute links are ordinary inside a container
            # image (/etc/localtime -> /usr/share/zoneinfo/...) -- so the fake
            # must not be stricter than the transport it stands in for.
            # 'tar' still blocks traversal outside the destination, which is
            # the property the backend's own _safe_name() also enforces.
            # The keyword does not exist on the 3.9 floor, where extractall()
            # already behaves like 'tar'.
            if sys.version_info >= (3, 12):
                archive.extractall(path, filter="tar")
            else:
                archive.extractall(path)
        return True


class _FakeExecSocket:
    """Docker exec socket stand-in over a finished local subprocess.

    Non-TTY Docker exec output is multiplexed with an 8-byte header per chunk
    (``stream``, three reserved bytes, then a big-endian length), which
    ``ContainerProcess`` demultiplexes.  The fake reproduces that framing so
    the production adapter's real parsing path runs.
    """

    def __init__(self, argv, tty):
        self._completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if tty:
            payload = self._completed.stdout + self._completed.stderr
        else:
            payload = b"".join(
                struct.pack(">BxxxI", stream, len(data)) + data
                for stream, data in (
                    (1, self._completed.stdout),
                    (2, self._completed.stderr),
                )
                if data
            )
        self._buffer = io.BytesIO(payload)
        self.closed = False

    @property
    def returncode(self):
        return self._completed.returncode

    def recv(self, size):
        return self._buffer.read(size)

    def sendall(self, value):
        # The child already exited, so writes are accepted and discarded --
        # the same observable behaviour as writing to a finished exec.
        return None

    def settimeout(self, value):
        return None

    def shutdown(self, how):
        return None

    def close(self):
        self.closed = True


class _FakeDockerAPI:
    """Minimal `docker.APIClient` surface used by ContainerHost.spawn."""

    def __init__(self):
        self._execs = {}
        self._next_id = 0

    def exec_create(self, container, **options):
        self._next_id += 1
        exec_id = f"fake-exec-{self._next_id}"
        self._execs[exec_id] = {"cmd": list(options.get("cmd", ())), "socket": None}
        return {"Id": exec_id}

    def exec_start(self, exec_id, socket=False, tty=False):
        entry = self._execs[exec_id]
        argv = entry["cmd"]
        stream = _FakeExecSocket(argv, tty)
        entry["socket"] = stream
        return stream

    def exec_inspect(self, exec_id):
        stream = self._execs[exec_id]["socket"]
        if stream is None:
            return {"Running": True, "ExitCode": None}
        return {"Running": False, "ExitCode": stream.returncode}

    def exec_resize(self, exec_id, *, height, width):
        return None


class _FakeDockerClient:
    def __init__(self, executor):
        self.executor = executor
        self.container = _FakeDockerContainer()
        self.containers = self
        # Real `docker.DockerClient` exposes the low-level API here; spawn
        # goes through it, so a fake without it made ContainerHost.spawn fail
        # with AttributeError while looking "covered".
        self.api = _FakeDockerAPI()

    def get(self, name):
        return self.container

    def close(self):
        return None


class FakeSSHHost:
    transport = "ssh"

    def __new__(cls):
        from hostctl.system._kinds import PosixHost
        from hostctl.transports.ssh._config import SSHConfig
        from hostctl.transports.ssh._providers import (
            SFTPPathProvider,
            SSHExecutorProvider,
        )
        from hostctl.transports.ssh._transport import _SSHTransport

        shell = POWERSHELL if os.name == "nt" else POSIX_SHELL
        # The Windows fake hands the line straight to CreateProcess and to
        # PowerShell, so that is the login shell it stands in for.
        config = SSHConfig(
            "fake",
            shell=shell,
            verify=False,
            login_shell="powershell" if os.name == "nt" else "auto",
        )
        transport = _SSHTransport(config)
        session = FakeSSHSession("ssh", LocalExecutor())
        session.connect()
        transport._ssh = session
        backend = LocalSFTPBackend()
        transport._sftp_backend = backend
        host = PosixHost(
            config,
            executor_providers=(SSHExecutorProvider(transport),),
            path_providers=(SFTPPathProvider(transport),),
            shell=shell,
        )
        host._conformance_cleanup = backend.close
        return host


class FakeWinRMHost:
    transport = "winrm"

    def __new__(cls):
        from hostctl.system._kinds import WindowsHost
        from hostctl.transports.winrm._config import WinRMConfig
        from hostctl.transports.winrm._pywinrm import _PywinrmStdinSession
        from hostctl.transports.winrm._providers import (
            WinRMExecutorProvider,
            WinRMPathProvider,
        )
        from hostctl.transports.winrm._transport import _WinRMTransport

        config = WinRMConfig(
            "fake",
            username="fake",
            password="fake",
            provider="pywinrm",
        )
        transport = _WinRMTransport(config)
        transport._leg._session = _PywinrmStdinSession(LocalWinRSProtocol())
        runner = WinRMFilesystemRunner()
        # Keep the transport-built backend and replace only the hop it runs
        # scripts through: its budget and chunking are what production uses.
        transport._path_backend._run = runner
        host = WindowsHost(
            config,
            executor_providers=(WinRMExecutorProvider(transport),),
            path_providers=(WinRMPathProvider(transport),),
            shell=POWERSHELL,
        )
        host._conformance_cleanup = runner.close
        return host


class FakeContainerHost:
    transport = "container"

    def __new__(cls):
        from hostctl.transports.container._config import ContainerConfig
        from hostctl.transports.container._host import ContainerHost
        from pathapi import Path as HostPath

        client = _FakeDockerClient(LocalExecutor())
        config = ContainerConfig("fake", client_factory=lambda **_: client)
        host = ContainerHost(config)
        return host


class FakeQEMUHost:
    transport = "qemu"
    flavour = "posix"

    def __new__(cls):
        from hostctl.transports.qemu._config import QEMUConfig
        from hostctl.transports.qemu._host import QEMUHost

        # The shipped helper is probed through `guest-exec`, which the
        # transport answers by interpreting GNU or PowerShell commands over
        # its sandbox.
        transport = LocalQGATransport(cls.flavour)
        host = QEMUHost(QEMUConfig("fake", transport_factory=lambda: transport))
        host.connect()
        # Without this the fake's sandbox was never closed, so its temporary
        # directory was collected instead of removed -- a `ResourceWarning`
        # that only became visible once the suite made warnings errors.
        host._conformance_cleanup = transport.close
        return host


class FakeQEMUWindowsHost(FakeQEMUHost):
    flavour = "windows"


class FakeSerialHost:
    transport = "serial"

    def __new__(cls):
        import serial
        from hostctl.console import RawConsoleProfile
        from hostctl.transports.serial._host import SerialConfig

        port = serial.serial_for_url("loop://", timeout=0.1, write_timeout=1)
        return SerialConfig(
            "loop://", serial_port=port, profile=RawConsoleProfile()
        )._create_host()


@dataclass(frozen=True)
class Provider:
    name: str
    factory: Callable[[], object]
    capabilities: frozenset[str]
    live: bool = False
    #: Why this transport cannot create symlinks, when ``symlink`` is absent
    #: from :attr:`capabilities`.  Required so a symlink skip always names a
    #: real transport limitation instead of an unexplained attribute error.
    symlink_gap: str = ""
    #: Surfaces the real host has but this fake cannot exercise (a Windows
    #: guest's `run` needs a PowerShell interpreter). The registry guard
    #: ignores them; the battery does not run them.
    unexercised: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if "path" in self.capabilities and "symlink" not in self.capabilities:
            if not self.symlink_gap:
                raise ValueError(
                    f"{self.name} must explain why it cannot create symlinks"
                )


def _local() -> tuple[object, Callable[[], None]]:
    return LocalHost(), lambda: None


def _fake(host_type: Callable[[], object]) -> tuple[object, Callable[[], None]]:
    host = host_type()
    return host, getattr(host, "_conformance_cleanup", lambda: None)


def fake_providers() -> tuple[Provider, ...]:
    """Return deterministic providers for every transport family.

    Each factory constructs a concrete :class:`Host` implementation with its
    own fake session/client boundary.  The fake boundary executes locally so
    the shared contract remains deterministic and network-free -- and every
    fake declares `local-python`: its target is this interpreter and this
    machine's filesystem.
    """

    return (
        Provider(
            "local",
            _local,
            frozenset(
                (
                    "run",
                    "path",
                    "args",
                    "cwd",
                    "env",
                    "input",
                    "timeout",
                    "symlink",
                    "local-python",
                )
            ),
        ),
        Provider(
            "ssh",
            lambda: _fake(FakeSSHHost),
            frozenset(
                (
                    "run",
                    "path",
                    "args",
                    "cwd",
                    "env",
                    "input",
                    "timeout",
                    "symlink",
                    # Backed by _FakeSSHChannel: a local subprocess presenting
                    # the asyncssh channel shape, so the production SSHProcess
                    # adapter really runs.  Never touches the network.
                    "spawn",
                    "local-python",
                )
            ),
        ),
        Provider(
            "winrm",
            lambda: _fake(FakeWinRMHost),
            # Its commands run in this machine's PowerShell as a Windows
            # server's would: pwsh on POSIX is not that (an unsuffixed
            # program, terminal mode sequences on stdout), so paths only.
            frozenset(
                (
                    "run",
                    "path",
                    "args",
                    "cwd",
                    "env",
                    "timeout",
                    "symlink",
                    "local-python",
                )
                if os.name == "nt"
                else ("path", "symlink", "local-python")
            ),
            unexercised=frozenset() if os.name == "nt" else frozenset(("run",)),
        ),
        Provider(
            "container",
            lambda: _fake(FakeContainerHost),
            # `spawn` is backed by _FakeDockerAPI/_FakeExecSocket: a local
            # subprocess wrapped in Docker's exec stream framing, so
            # ContainerProcess's real demultiplexing runs.  No daemon, no
            # socket, no network.
            frozenset(
                (
                    "run",
                    "path",
                    "args",
                    "cwd",
                    "env",
                    "symlink",
                    "spawn",
                    "local-python",
                )
            ),
        ),
        Provider(
            "qemu",
            lambda: _fake(FakeQEMUHost),
            # No "cwd" and no "env": guest-exec has neither. It carries an
            # `env` list, but the guest agent applies it as envp, which
            # REPLACES the environment -- so hostctl embeds assignments in a
            # rendered script and a direct `Exec` refuses them, exactly as it
            # already refused cwd.
            frozenset(("run", "path", "args", "input", "timeout", "local-python")),
            symlink_gap=(
                "QEMU Guest Agent has no symlink RPC (guest-file-* covers only "
                "open/read/write/seek/flush/close)"
            ),
        ),
        Provider(
            "qemu-windows",
            lambda: _fake(FakeQEMUWindowsHost),
            # Paths only: the shipped Windows helper runs the WinRM scripts
            # through guest-exec, which the transport interprets.
            frozenset(("path", "local-python")),
            symlink_gap=(
                "QEMU Guest Agent has no symlink RPC (guest-file-* covers only "
                "open/read/write/seek/flush/close)"
            ),
            unexercised=frozenset(("run",)),
        ),
        Provider(
            "serial",
            lambda: _fake(FakeSerialHost),
            # A serial console is a persistent merged byte stream, so spawn is
            # its native mode; `loop://` is pyserial's in-memory loopback and
            # opens no device and no socket.
            frozenset(("session", "spawn", "local-python")),
        ),
    )


class _ChrootSandbox:
    """Map a remote path under an SFTP chroot to the file behind it."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)

    def local(self, remote: str) -> Path:
        return self.root.joinpath(*[part for part in remote.split("/") if part])


def _ssh_inprocess() -> tuple[object, Callable[[], None]]:
    from pathapi import PosixPathname

    from .inprocess_ssh import shared_login_shell_server

    server = shared_login_shell_server()
    host = server.config(
        shell=POWERSHELL if os.name == "nt" else POSIX_SHELL,
        pathname=PosixPathname,
        login_shell="cmd" if os.name == "nt" else "posix",
    )._create_host()
    host.sandbox = _ChrootSandbox(server.sftp_root)
    return host, lambda: None


def deterministic_providers() -> tuple[Provider, ...]:
    """`fake_providers()` plus the in-process asyncssh server leg.

    `ssh-inproc` runs production asyncssh, sftppath's `AsyncSSHBackend` and
    a real login shell against a server on 127.0.0.1, so it is offline and
    a failure there fails rather than skips.
    """
    return fake_providers() + (
        Provider(
            "ssh-inproc",
            _ssh_inprocess,
            # `symlink` on Windows too: the server calls os.symlink, and a
            # host without Developer Mode raises PermissionError, which the
            # symlink cases already report as a host-policy skip.
            frozenset(
                (
                    "run",
                    "path",
                    "args",
                    "cwd",
                    "env",
                    "input",
                    "timeout",
                    "symlink",
                    "spawn",
                    "local-python",
                )
            ),
        ),
    )


def contract_providers() -> tuple[Provider, ...]:
    """Every leg the contract suites run over: deterministic plus live.

    The live `local` and `loop-serial` legs duplicate the `local` and
    `serial` fakes, so they stay with `test_live.py`.
    """
    return deterministic_providers() + tuple(
        provider
        for provider in live_providers()
        if provider.name not in ("local", "loop-serial")
    )


def require(provider: Provider, token: str) -> None:
    """Skip unless `provider` declares `token`, naming both."""
    if token not in provider.capabilities:
        pytest.skip(f"{provider.name} lacks {token}")


def conformance_path(host, provider: Provider, tmp_path: Path, *parts: str):
    """Return an existing, transport-native scratch root joined with parts."""

    token = tmp_path.name
    if provider.live:
        # A live remote has no `/hostctl-conformance`; only one on this
        # machine can be handed `tmp_path`.
        require(provider, "local-python")
    if provider.name in ("winrm", "qemu-windows"):
        root = host.path(r"C:\hostctl-conformance", token)
    elif provider.name in ("ssh", "ssh-inproc", "qemu"):
        root = host.path("/hostctl-conformance", token)
    else:
        root = host.path(tmp_path)
    if provider.name != "container":
        root.mkdir(parents=True, exist_ok=True)
    return root.joinpath(*parts)


# Live legs address a real remote whose symlink policy this process cannot
# know ahead of time (a Windows target without Developer Mode, a read-only
# guest, a container image with no writable parent).  They therefore stay out
# of the symlink capability set and say why.
_LIVE_SYMLINK_GAP = "live symlink support depends on the real remote's policy"


def live_providers() -> tuple[Provider, ...]:
    providers = [
        Provider(
            "local",
            _local,
            frozenset(("run", "path", "symlink")),
            True,
        )
    ]
    providers.append(
        Provider("loop-serial", _loop_serial, frozenset(("session",)), True)
    )
    if os.environ.get("HOSTCTL_TEST_SSH_LOCAL") == "1":
        # The SSH fixture is intentionally environment-only.  Connection
        # failures are reported as pytest skips by provider_context, never
        # replaced with LocalHost. The server is on this machine, so it runs
        # this interpreter and sees `tmp_path`: hence `local-python`.
        providers.append(
            Provider(
                "ssh-local",
                _ssh_local,
                frozenset(
                    (
                        "run",
                        "path",
                        "args",
                        "cwd",
                        "env",
                        "input",
                        "timeout",
                        "spawn",
                        "local-python",
                    )
                ),
                True,
                symlink_gap=_LIVE_SYMLINK_GAP,
            )
        )
    if os.environ.get("HOSTCTL_TEST_DOCKER") == "1":
        # Registered on the gate alone: an unreachable engine fails the
        # factory, which `provider_context` reports as a skip with the cause.
        providers.append(
            Provider(
                "docker-live",
                _docker_live,
                frozenset(("run", "path", "spawn")),
                True,
                symlink_gap=_LIVE_SYMLINK_GAP,
            )
        )
    for name, variable, capabilities in (
        ("ssh-uri", "HOSTCTL_TEST_SSH_URI", frozenset(("run", "path", "spawn"))),
        ("winrm-uri", "HOSTCTL_TEST_WINRM_URI", frozenset(("run", "path"))),
        ("qemu-uri", "HOSTCTL_TEST_QEMU_URI", frozenset(("run", "path"))),
    ):
        uri = os.environ.get(variable)
        if uri:
            providers.append(
                Provider(
                    name,
                    lambda uri=uri: _uri_live(uri),
                    capabilities,
                    True,
                    symlink_gap=_LIVE_SYMLINK_GAP,
                )
            )
    return tuple(providers)


def _uri_live(uri: str) -> tuple[object, Callable[[], None]]:
    from hostctl.host._config import HostConfig

    options = {}
    scheme = uri.split(":", 1)[0].casefold()
    if os.environ.get("HOSTCTL_TEST_PASSWORD"):
        options["password"] = os.environ["HOSTCTL_TEST_PASSWORD"]
    if scheme.startswith(("ssh", "qga+")):
        if os.environ.get("HOSTCTL_TEST_SSH_KEY"):
            options["client_keys"] = os.environ["HOSTCTL_TEST_SSH_KEY"]
        if os.environ.get("HOSTCTL_TEST_KNOWN_HOSTS"):
            options["known_hosts"] = os.environ["HOSTCTL_TEST_KNOWN_HOSTS"]
    config = HostConfig(uri, **options)
    host = config._create_host()
    host.connect()
    return host, host.close


def _ssh_local() -> tuple[object, Callable[[], None]]:
    """The localhost sshd leg, POSIX by default.

    `HOSTCTL_TEST_SSH_FLAVOUR=windows` points it at a Windows OpenSSH
    server instead: the only live leg for the one combination with a
    documented double parse, a `cmd` command line delivered to a `cmd.exe`
    login shell.
    """
    from pathapi import PosixPathname, WindowsPathname

    from hostctl.transports.ssh._config import SSHConfig
    from hostctl.shell import CMD, POSIX_SHELL

    windows = os.environ.get("HOSTCTL_TEST_SSH_FLAVOUR", "posix") == "windows"
    config = SSHConfig(
        "127.0.0.1",
        port=int(os.environ.get("HOSTCTL_TEST_SSH_PORT", "22")),
        username=os.environ.get(
            "HOSTCTL_TEST_SSH_USER", os.environ.get("USER", "runner")
        ),
        client_keys=os.environ.get("HOSTCTL_TEST_SSH_KEY") or None,
        verify=False,
        shell=CMD if windows else POSIX_SHELL,
        pathname=WindowsPathname if windows else PosixPathname,
    )
    host = config._create_host()
    try:
        host.connect()
    except Exception:
        host.close()
        raise
    return host, host.close


def _loop_serial() -> tuple[object, Callable[[], None]]:
    import serial
    from hostctl.console import RawConsoleProfile
    from hostctl.transports.serial._host import SerialConfig

    port = serial.serial_for_url("loop://", timeout=0.1, write_timeout=1)
    config = SerialConfig(
        "loop://",
        serial_port=port,
        profile=RawConsoleProfile(),
    )
    host = config._create_host()
    host.connect()
    return host, host.close


def _docker_live() -> tuple[object, Callable[[], None]]:
    from hostctl.transports.container._config import ContainerConfig

    config = ContainerConfig(
        os.environ.get("HOSTCTL_TEST_DOCKER_CONTAINER", "hostctl-conformance"),
    )
    host = config._create_host()
    try:
        host.connect()
    except Exception:
        host.close()
        raise
    return host, host.close


def _sandbox_for(host, provider: Provider, path):
    """Return the `_Sandbox` backing a fake provider's paths, or None.

    The fakes present target-flavoured absolute paths (`/hostctl-conformance/
    ...`, `C:\\hostctl-conformance\\...`) that have no local existence -- each
    maps into a private temporary root.  Reaching that root is the only way to
    drive a real filesystem call against a fake remote path.

    Each fake reaches its sandbox by a different route (`_sftp_backend._client`
    for SFTP, `_path_backend.runner` for WinRM, the transport itself for QGA),
    so this walks object attributes breadth-first rather than encoding one
    chain per transport -- a hardcoded chain silently returns None when a fake
    is restructured, which reintroduces exactly the misreported skip this
    helper exists to prevent.
    """

    if provider.live or provider.name == "local":
        return None
    roots = list(getattr(path, "_providers", ()) or ())
    roots += [host]
    seen: set = set()
    queue = list(roots)
    while queue:
        current = queue.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        sandbox = getattr(current, "sandbox", None)
        if sandbox is not None and hasattr(sandbox, "local"):
            return sandbox
        for value in list(getattr(current, "__dict__", {}).values()):
            if hasattr(value, "__dict__"):
                queue.append(value)
    return None


def conformance_utime(host, provider: Provider, path, times) -> bool:
    """Set `path`'s mtime through whatever really stores it.

    Returns False only when the provider genuinely cannot set timestamps, so a
    caller can skip for that reason alone.  `os.utime(str(path))` is NOT a
    substitute: for every fake remote provider that call targets a local path
    that does not exist, raising `FileNotFoundError` -- an `OSError` that reads
    as "this transport has no timestamp support" while actually meaning the
    test pointed at the wrong filesystem.
    """

    target = str(path)
    sandbox = _sandbox_for(host, provider, path)
    if sandbox is not None:
        target = str(sandbox.local(target))
    try:
        os.utime(target, times)
    except (OSError, NotImplementedError):
        return False
    return True


@contextlib.contextmanager
def provider_context(provider: Provider) -> Iterator[object]:
    try:
        value = provider.factory()
    except Exception as exc:
        if provider.live:
            pytest.skip(
                f"{provider.name} live leg unavailable: {type(exc).__name__}: {exc}"
            )
        raise
    if isinstance(value, tuple) and len(value) == 2:
        host, cleanup = value
    else:
        host, cleanup = value, lambda: None
    try:
        yield host
    finally:
        try:
            close = getattr(host, "close", None)
            if close:
                close()
        finally:
            cleanup()
