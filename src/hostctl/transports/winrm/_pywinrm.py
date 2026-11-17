"""pywinrm-backed WinRS execution."""

from __future__ import annotations

import dataclasses
import subprocess
import time
import typing

from ...executor import (
    expired,
    CaptureOutput,
    command_text,
    CommandArgument,
    Executor,
    CommandLike,
    ExecutorCapability,
    StreamTarget,
    CommandInput,
    dispatch_output,
    capture_streams,
    wants_text,
)
from ...executor import _OMITTED, _Omitted
from ...shell._powershell import STDIN_SCRIPT_BOOTSTRAP


class _WinRMResponse(typing.Protocol):
    status_code: int
    std_out: bytes
    std_err: bytes


class WinRMSession(typing.Protocol):
    def run_ps(
        self, script: str, *, timeout: typing.Union[float, None, _Omitted] = _OMITTED
    ) -> _WinRMResponse: ...


@dataclasses.dataclass
class _Response:
    status_code: int
    std_out: bytes
    std_err: bytes


#: Largest single Send to the remote shell: 64 KiB of script is about 87 KB once
#: WS-Man base64-encodes it, under the smallest default `MaxEnvelopeSizekb` (150).
_STDIN_CHUNK = 64 * 1024


# One argument, quoted for the command line WinRS builds: with `skip_cmd_shell`
# it joins the arguments with spaces and quotes nothing.
_PS_ARGV = (
    "-NoProfile",
    "-NonInteractive",
    "-Command",
    subprocess.list2cmdline((STDIN_SCRIPT_BOOTSTRAP,)),
)


def _receive_timeouts() -> typing.Tuple[typing.Type[BaseException], ...]:
    """pywinrm's "no output within the operation timeout", which is a retry."""
    try:
        from winrm.exceptions import WinRMOperationTimeoutError
    except ImportError:
        return ()
    return (WinRMOperationTimeoutError,)


class _PywinrmStdinSession:
    """Run a script through pywinrm's `Protocol`, with the script on stdin.

    `Session.run_ps` puts the script on a `powershell -encodedcommand` line
    that cmd.exe parses and caps near 8 KB. Here PowerShell starts directly
    (`skip_cmd_shell`) with a one-line `-Command` that reads standard input to
    its end and runs that text, so no command line bounds the script and no
    file is written. `-Command` writes plain text to stderr, so there is no
    CLIXML to strip.

    `timeout` is the total deadline of one call in seconds (`None` for none).
    """

    def __init__(
        self, protocol: typing.Any, timeout: typing.Optional[float] = None
    ) -> None:
        self._protocol = protocol
        self.timeout = timeout

    def run_ps(
        self, script: str, *, timeout: typing.Union[float, None, _Omitted] = _OMITTED
    ) -> _Response:
        """Run one script; a given `timeout` (`None`: none) replaces the session's."""
        protocol = self._protocol
        limit = self.timeout if timeout is _OMITTED else timeout
        started = time.monotonic()
        payload = script.encode("utf-8")
        shell = protocol.open_shell()
        command_id = None
        timed_out = False
        try:
            command_id = protocol.run_command(
                shell,
                "powershell.exe",
                list(_PS_ARGV),
                console_mode_stdin=False,
                skip_cmd_shell=True,
            )
            last = len(payload) - 1
            for start in range(0, max(len(payload), 1), _STDIN_CHUNK):
                protocol.send_command_input(
                    shell,
                    command_id,
                    payload[start : start + _STDIN_CHUNK],
                    end=start + _STDIN_CHUNK > last,
                )
            out, err, status = self._receive(shell, command_id, limit, started)
        except subprocess.TimeoutExpired:
            timed_out = True
            raise
        finally:
            try:
                try:
                    if command_id is not None:
                        # The WinRS `terminate` signal; deleting the shell
                        # then ends whatever it still runs.
                        protocol.cleanup_command(shell, command_id)
                finally:
                    protocol.close_shell(shell)
            except Exception:
                # Past the deadline the timeout is the error to report.
                if not timed_out:
                    raise
        return _Response(status, out, err)

    def _receive(
        self,
        shell: str,
        command_id: str,
        limit: typing.Optional[float],
        started: float,
    ) -> typing.Tuple[bytes, bytes, int]:
        """Collect output until the command ends or `limit` seconds pass.

        Checked between Receives: a server holds each one for up to the
        WS-Man operation timeout when the command prints nothing, so the
        deadline is noticed within that long (20 s) of passing.
        """
        retry = _receive_timeouts()
        stdout, stderr = [], []
        while True:
            if limit is not None and time.monotonic() - started >= limit:
                raise expired("powershell.exe", limit, orphaned=True)
            try:
                out, err, status, done = self._protocol.get_command_output_raw(
                    shell, command_id
                )
            except retry:
                continue
            stdout.append(out)
            stderr.append(err)
            if done:
                return b"".join(stdout), b"".join(stderr), status

    def close(self) -> None:
        return None


class WinRMExecutor(Executor[subprocess.CompletedProcess]):
    """Execute finalized PowerShell scripts through a WinRM session.

    `manages_status` declares that the session reports the remote status
    itself, so the flavour's own `exit` epilogue must stay off the script.
    `accepts_timeout` lets `run(timeout=)` through as the session's per-call
    deadline (`None` for none); without it a `timeout=` is refused. An
    omitted `timeout` leaves the session's own. `transport_timeout` names the
    deadline a timeout raised without one is reported against.

    Not a `BufferedExecutor`: an omitted timeout here is not resolved to a
    number but left out of `run_ps` for the session to apply, and the
    session may refuse a given one (`accepts_timeout`).
    """

    executor_capabilities = frozenset((ExecutorCapability.SCRIPT,))

    def __init__(
        self,
        session: typing.Callable[[], WinRMSession],
        transport_timeout: typing.Optional[
            typing.Callable[[], typing.Optional[float]]
        ] = None,
        *,
        manages_status: bool = False,
        accepts_timeout: bool = False,
    ) -> None:
        self._session = session
        self._transport_timeout = transport_timeout
        self._accepts_timeout = accepts_timeout
        capabilities = {ExecutorCapability.SCRIPT}
        if manages_status:
            capabilities.add(ExecutorCapability.MANAGES_STATUS)
        self.executor_capabilities = frozenset(capabilities)

    def __call__(
        self,
        command: CommandLike,
        *args: CommandArgument,
        bufsize: int = -1,
        stdin: typing.Optional[StreamTarget] = None,
        stdout: typing.Optional[StreamTarget] = None,
        stderr: typing.Optional[StreamTarget] = None,
        capture_output: CaptureOutput = True,
        check: bool = True,
        encoding: typing.Optional[str] = None,
        errors: typing.Optional[str] = None,
        input: CommandInput = None,
        timeout: typing.Union[float, None, _Omitted] = _OMITTED,
        text: typing.Optional[bool] = None,
        **options: object,
    ) -> subprocess.CompletedProcess:
        if options:
            raise TypeError(f"unsupported WinRM executor option: {sorted(options)[0]}")
        if args:
            raise NotImplementedError("WinRMExecutor does not support native arguments")
        command = command_text(command)
        if (
            timeout is not _OMITTED
            and timeout is not None
            and not self._accepts_timeout
        ):
            raise NotImplementedError(
                "WinRMExecutor timeout is unsupported; configure transport timeouts"
            )
        if stdin is not None or input is not None:
            raise NotImplementedError("WinRMExecutor does not support stdin/input")
        stdout, stderr = capture_streams(capture_output, stdout, stderr)
        try:
            session = self._session()
            if timeout is _OMITTED:
                result = session.run_ps(command)
            else:
                result = session.run_ps(command, timeout=timeout)
        except Exception as exc:
            normalized = self._normalize_error(exc, command, timeout)
            if normalized is exc:
                raise
            raise normalized from exc
        out = result.std_out
        err = result.std_err
        if wants_text(text, encoding, errors):
            codec = encoding or "utf-8"
            out = out.decode(codec, errors or "strict")
            err = err.decode(codec, errors or "strict")

        if stderr is subprocess.STDOUT:
            if out is not None:
                out += err
            err = None
        out, err = dispatch_output(
            stdout,
            stderr,
            out,
            err,
            encoding=encoding,
            errors=errors,
        )

        completed = subprocess.CompletedProcess(
            args=command,
            returncode=result.status_code,
            stdout=out,
            stderr=err,
        )
        if check:
            completed.check_returncode()
        return completed

    def _normalize_error(
        self,
        exc: Exception,
        command: str,
        timeout: typing.Union[float, None, _Omitted] = None,
    ) -> Exception:
        # The dependency-free cases FIRST. Returning early on the optional
        # import also disabled this branch, so on a native-only install --
        # the documented password-free Windows path, which needs no winrm
        # extra -- a timeout crossed the boundary as a builtin `TimeoutError`
        # and `except subprocess.TimeoutExpired` did not catch it.
        if timeout is _OMITTED:
            timeout = None
        if timeout is None and self._transport_timeout:
            timeout = self._transport_timeout()
        if isinstance(exc, subprocess.TimeoutExpired) and exc.timeout is not None:
            # The session knows which deadline it enforced.
            timeout = exc.timeout
        if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            return expired(command, timeout, orphaned=True)
        try:
            import requests
            import winrm.exceptions
        except ImportError:
            return exc
        if isinstance(exc, winrm.exceptions.AuthenticationError):
            return PermissionError(str(exc))
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            # Also a `Timeout`, but this request never reached the server: a
            # failure to connect, as the native leg reports its `-OpenTimeout`.
            return ConnectionError(str(exc))
        if isinstance(
            exc,
            (
                requests.exceptions.Timeout,
                winrm.exceptions.WinRMOperationTimeoutError,
            ),
        ):
            # WinRS has no cancel, so the remote command keeps running.
            return expired(command, timeout, orphaned=True)
        if isinstance(
            exc,
            (
                requests.exceptions.ConnectionError,
                winrm.exceptions.WinRMTransportError,
                winrm.exceptions.WSManFaultError,
            ),
        ):
            return ConnectionError(str(exc))
        return exc
