"""Transport-independent shell construction and executor binding."""

import os
import shutil
import subprocess
import sys
import typing
from collections import deque
from pathlib import PurePosixPath

import pytest

from hostctl.shell import (
    BASH,
    CMD,
    FISH,
    POSIX_SHELL,
    POWERSHELL,
    PWSH,
    ZSH,
    register_shell_flavour,
    shell_flavour,
)
from hostctl.transports.container._config import ContainerConfig
from hostctl.shell._grammar import Cmdlet
from hostctl.executor import (
    Executor,
    ExecutorCapability,
    CommandLike,
    ExecutionOptions,
)
from hostctl.transports.local._host import LocalConfig
from hostctl.transports.qemu._config import QEMUConfig
from hostctl.shell._shell import Shell, ShellSession
from hostctl.shell._vocabulary import ShellOperator
from hostctl.transports.ssh._config import SSHConfig
from hostctl.transports.winrm._config import WinRMConfig
from hostctl.transports.ssh._transport import _SSHTransport
from hostctl.transports.winrm._transport import _WinRMTransport
from hostctl.transports.winrm._psrp import PSRPExecutor
from hostctl.executor import Executor as ModuleExecutor
from hostctl.transports.ssh._executor import SSHExecutor
from hostctl.transports.winrm._pywinrm import WinRMExecutor


def test_shell_callable_executor_receives_one_script():
    commands = []
    shell = Shell(POWERSHELL, commands.append)

    result = shell.run(
        ["Write-Output", "first"],
        ["Write-Output", "second"],
        cwd=r"C:\Temp",
        env={"NAME": "value"},
    )

    assert result is None
    assert len(commands) == 1
    assert "Write-Output" in commands[0]
    assert "Set-Location -LiteralPath 'C:\\Temp'" in commands[0]
    assert "$env:NAME='value'" in commands[0]


def test_executor_contracts_are_direct_hostctl_api():
    assert Executor is ModuleExecutor
    assert Executor not in Shell.__mro__
    assert Executor in SSHExecutor.__mro__
    assert Executor in WinRMExecutor.__mro__


def test_executor_contract_declares_subprocess_basics():
    hints = typing.get_type_hints(Executor.__call__)
    assert {
        "stdin",
        "stdout",
        "stderr",
        "cwd",
        "env",
        "capture_output",
        "check",
        "encoding",
        "errors",
        "input",
        "timeout",
        "text",
    } <= hints.keys()


def test_shell_accepts_host_shaped_executor():
    class _Host:
        shell_flavour = POSIX_SHELL

        def __init__(self):
            self.calls = []

        def run(self, *cmds, **options):
            self.calls.append((cmds, options))
            return 7

    host = _Host()
    shell = Shell(POSIX_SHELL, host)

    # A shell over a host IS that host's run: the host renders its own layer.
    assert shell.run("echo hello", env={"NAME": "a b"}) == 7
    assert host.calls == [(("echo hello",), {"env": {"NAME": "a b"}})]


def test_shell_over_a_host_refuses_a_flavour_the_host_does_not_use():
    class _Host:
        shell_flavour = POSIX_SHELL

        def run(self, *cmds, **options):
            raise AssertionError("not reached")

    with pytest.raises(ValueError, match="powershell"):
        Shell(POWERSHELL, _Host())


def test_shell_is_not_an_executor_and_calling_it_configures():
    shell = Shell(POSIX_SHELL, lambda command: command)

    assert not hasattr(shell, "execute")
    configured = shell(cwd="/srv", env={"A": "1"})
    assert isinstance(configured, Shell)
    assert (configured.cwd, configured.env) == ("/srv", {"A": "1"})
    with pytest.raises(TypeError, match=r"host\.executor"):
        shell("prog", "arg")
    with pytest.raises(AttributeError):
        shell.env = {}


def test_shell_passes_context_separately_when_executor_accepts_it():
    calls = []

    def executor(command, *, cwd=None, env=None):
        calls.append((command, cwd, env))
        return "done"

    shell = Shell(POSIX_SHELL, executor)
    result = shell.run(
        "echo hello",
        cwd=PurePosixPath("/tmp/work"),
        env={"NAME": "value"},
    )

    assert result == "done"
    assert calls == [
        (
            "echo hello",
            PurePosixPath("/tmp/work"),
            {"NAME": "value"},
        )
    ]


def test_shell_run_rejects_options_the_executor_cannot_accept():
    shell = Shell(POSIX_SHELL, lambda command: command)

    with pytest.raises(TypeError, match="executor does not accept timeout"):
        shell.run("echo hello", timeout=3)


def test_shell_embeds_cwd_the_executor_cannot_carry():
    scripts = []
    Shell(POSIX_SHELL, scripts.append).run("echo hello", cwd="/tmp")

    assert scripts == ["cd -- /tmp&&{ echo hello; }"]


def test_shell_forwards_executor_io_and_text_options_unchanged():
    calls = []

    def executor(command, *, stdin=None, stdout=None, encoding=None, text=False):
        calls.append((command, stdin, stdout, encoding, text))
        return "result"

    shell = Shell(POSIX_SHELL, executor)
    result = shell.run(
        "echo hello",
        stdin="input-stream",
        stdout="output-stream",
        encoding="utf-8",
        text=True,
    )

    assert result == "result"
    assert calls == [
        (
            "echo hello",
            "input-stream",
            "output-stream",
            "utf-8",
            True,
        )
    ]


def test_executor_can_distinguish_command_from_script_by_value_type():
    calls = []

    def executor(command):
        calls.append(command)

    shell = Shell(POSIX_SHELL, executor)
    shell.run(PurePosixPath("/usr/bin/true"))
    shell.run("printf direct-shell-text")
    shell.run(("printf", "%s", "hello"))

    assert calls == [
        "/usr/bin/true",
        "printf direct-shell-text",
        "printf %s hello",
    ]


def test_shell_passes_native_args_only_when_executor_supports_them():
    class _NativeExecutor:
        executor_capabilities = frozenset((ExecutorCapability.ARGS,))

        def __init__(self):
            self.calls = []

        def __call__(self, command, *args):
            self.calls.append((command, args))

    executor = _NativeExecutor()
    Shell(POSIX_SHELL, executor).run(("/usr/bin/tool", "--name", "value with spaces"))

    # An argv executor gets the shell's own invocation: one script argument.
    assert executor.calls == [
        ("/bin/sh", ("-c", "/usr/bin/tool --name 'value with spaces'"))
    ]


def test_shell_renders_args_when_executor_has_no_native_args():
    calls = []
    Shell(POSIX_SHELL, calls.append).run(
        ("/usr/bin/tool", "--name", "value with spaces")
    )

    assert calls == ["/usr/bin/tool --name 'value with spaces'"]


def test_posix_raw_commands_preserve_shell_operators():
    script = POSIX_SHELL.script(
        (
            "printf first && printf second",
            "printf third | cat > output.txt",
        )
    )

    assert script == (
        "printf first && printf second;" "printf third | cat > output.txt"
    )


def test_shell_flavour_environment_script_is_reusable():
    assert (
        POSIX_SHELL.environment_script({"NAME": "value with spaces", b"BYTES": b"data"})
        == "export NAME='value with spaces';export BYTES=data"
    )


@pytest.mark.parametrize("flavour", [POSIX_SHELL, FISH, POWERSHELL, CMD])
def test_shell_flavours_reject_control_characters(flavour):
    with pytest.raises(ValueError, match="control"):
        flavour.quote("bad\x00value")


def test_shell_normalizes_bytes_deques_and_empty_commands():
    assert POSIX_SHELL.script((b"echo hi",)) == "'echo hi'"
    assert POSIX_SHELL.script((deque(("printf", "%s", "ok")),)) == "printf %s ok"
    assert POSIX_SHELL.script(("", "echo ok")) == "echo ok"
    with pytest.raises(ValueError, match="must not be empty"):
        POSIX_SHELL.script(((),))


def test_powershell_doubles_all_tokenizer_smart_quotes():
    assert POWERSHELL.quote("it's ‘smart’‚safe‛") == "'it''s ‘‘smart’’‚‚safe‛‛'"


def test_shell_environment_invalid_bytes_key_is_value_error():
    with pytest.raises(ValueError, match="invalid environment"):
        POSIX_SHELL.environment_script({b"\xff": "value"})


def test_powershell_execution_has_native_exit_status_epilogue():
    calls = []
    Shell(POWERSHELL, calls.append).run("Write-Output ok")
    assert calls[-1].endswith(POWERSHELL.execution_epilogue)


def test_cmd_disables_delayed_expansion_and_batch_percent_doubling():
    assert "/v:off" in CMD.command(("echo ok",)).command
    assert "%%" not in CMD.environment_script({"VALUE": "%PATH%"})
    assert "^%" in CMD.environment_script({"VALUE": "%PATH%"})
    assert (
        POWERSHELL.environment_script({"NAME": "value with spaces", b"BYTES": b"data"})
        == "$env:NAME='value with spaces';$env:BYTES='data'"
    )
    assert (
        POSIX_SHELL.environment_script({"PORT": 8080, "RATIO": 1.5, "ENABLED": True})
        == "export PORT=8080;export RATIO=1.5;export ENABLED=True"
    )


def test_posix_structured_commands_quote_operators_as_arguments():
    script = POSIX_SHELL.script(
        (
            ("printf", "%s", "left && right"),
            ("printf", "%s", b"bytes | data"),
        )
    )

    assert script == ("printf %s 'left && right';" "printf %s 'bytes | data'")


def test_posix_multiple_path_commands_are_quoted_individually():
    script = POSIX_SHELL.script(
        (
            PurePosixPath("/opt/first command"),
            PurePosixPath("/opt/second command"),
        )
    )

    assert script == "'/opt/first command';'/opt/second command'"


def test_explicit_shell_operators_compose_structured_commands():
    script = POSIX_SHELL.script(
        (
            ("printf", "%s", "first"),
            ShellOperator.AND,
            ("printf", "%s", "second"),
            ShellOperator.PIPE,
            ("cat",),
            ShellOperator.REDIRECT,
            PurePosixPath("/tmp/output file"),
        )
    )

    # Spaces around the redirect: fused, a command ending in a digit
    # ("tail -n 50 log>>report") reads as a file-descriptor number.
    assert script == ("printf %s first&&printf %s second|cat > " "'/tmp/output file'")


def test_shell_operators_must_be_infix():
    with pytest.raises(ValueError, match="between commands"):
        POSIX_SHELL.script((ShellOperator.AND, ("true",)))
    with pytest.raises(ValueError, match="followed by"):
        POSIX_SHELL.script((("true",), ShellOperator.AND))


def test_windows_powershell_rejects_nonportable_and_operator():
    with pytest.raises(NotImplementedError, match="not portable"):
        POWERSHELL.script(
            (
                ("Write-Output", "first"),
                ShellOperator.AND,
                ("Write-Output", "second"),
            )
        )


def test_powershell_7_supports_pipeline_chain_operators():
    assert (
        PWSH.script(
            (("Write-Output", "first"), ShellOperator.AND, ("Write-Output", "second"))
        )
        == "& 'Write-Output' 'first' && & 'Write-Output' 'second'"
        + PWSH.execution_epilogue
    )


def test_common_shell_executables_are_explicit():
    assert POSIX_SHELL.default_executable == "/bin/sh"
    assert BASH.default_executable == "/bin/bash"
    assert ZSH.default_executable == "/bin/zsh"
    assert FISH.default_executable == "/usr/bin/fish"
    assert CMD.default_executable == "cmd.exe"
    assert POWERSHELL.default_executable == "powershell.exe"
    assert POWERSHELL.major_version == 5
    assert PWSH.default_executable == "pwsh"
    assert PWSH.major_version == 7


def test_cmd_shell_renders_environment_cwd_args_and_operators():
    script = CMD.script(
        (
            ("tool.exe", "value & data"),
            ShellOperator.AND,
            ("echo", "done"),
        ),
        cwd=r"C:\Program Files",
        env={"NAME": "100%"},
    )
    assert script == (
        # Unquoted `set`, so the caret escapes actually reach cmd's parser,
        # and a quoted `cd` target, so a path with a space stays one operand.
        "set NAME=100^%&"
        'cd /d "C:\\Program Files"&&'
        # Grouped, so the `&&` guards every command rather than only the
        # first: `cd X && a & b` would run `b` in the login directory.
        '(tool.exe ^"value ^& data^"&&echo(done)'
    )


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
def test_cmd_shell_operators_execute_on_windows():
    command = CMD.command(
        (
            ("cmd", "/c", "echo A"),
            ShellOperator.AND,
            ("cmd", "/c", "echo B"),
        )
    )

    result = subprocess.run(
        command.command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["A", "B"]


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
@pytest.mark.parametrize(
    "value",
    ("a b", "%PATH%", "a & b", 'quote"value', "bang!", "snowman \N{SNOWMAN}"),
)
def test_cmd_external_structured_arguments_round_trip_on_windows(value):
    code = "import sys; print(ascii(sys.argv[1]))"
    command = CMD.command(((sys.executable, "-c", code, value),))

    result = subprocess.run(
        command.command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == ascii(value)


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
def test_cmd_builtin_arguments_do_not_leak_escaping():
    command = CMD.command((("echo", "%PATH% & bang!"),))

    result = subprocess.run(
        command.command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "%PATH% & bang!"


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None or shutil.which("cmd.exe") is None,
    reason="needs Windows PowerShell and cmd.exe",
)
@pytest.mark.parametrize(
    "value",
    ("plain", "a b", "%OS%", "100%", "c^d", "(x)"),
)
def test_powershell_command_survives_a_remote_cmd_login_shell(value):
    """`command()` is the string an SSH exec channel submits, and Windows
    OpenSSH's default shell is cmd.exe, which parses it before PowerShell
    ever sees it. Escaping with `subprocess.list2cmdline` -- a CreateProcess
    rule that escapes nothing for a shell -- failed all 7 measured values,
    one of them by running text an argument carried. The script is one line
    of single-quoted text with every `"`, `%` and newline spelled `[char]N`, so
    cmd.exe finds nothing in it to parse."""
    code = "import sys; print(ascii(sys.argv[1]))"
    rendered = POWERSHELL.command(((sys.executable, "-c", code, value),))

    # Exactly what a stock Windows OpenSSH server does with the string: it is
    # the command line, verbatim, not an argument that gets quoted again.
    result = subprocess.run(
        "cmd.exe /d /c " + rendered.command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ascii(value)


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None or shutil.which("cmd.exe") is None,
    reason="needs Windows PowerShell and cmd.exe",
)
def test_powershell_command_is_inert_under_cmd():
    hostile = 'a" & echo INJECTED & "'
    rendered = POWERSHELL.command((Cmdlet("Write-Output", hostile),))

    result = subprocess.run(
        "cmd.exe /d /c " + rendered.command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [hostile]


def test_cmd_declines_argv_invocation_rather_than_corrupting_it():
    """`invocation()` returns argv, and a cmd script cannot survive it.

    Every consumer delivers argv through an exec-style API; on Windows that
    applies CreateProcess quoting, which escapes the quotes cmd's own parser
    needs. The argv form corrupted 14 of 16 adversarial values, and no argv
    element can encode an unescaped quote, so it is refused.
    """
    with pytest.raises(NotImplementedError, match="CommandLine"):
        CMD.invocation("echo hi")
    assert CMD.argv_invocation is False
    assert POSIX_SHELL.argv_invocation is True
    assert POWERSHELL.argv_invocation is True


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
@pytest.mark.parametrize(
    "value",
    ("plain", "a b", "%OS%", "a&b", 'say "hi"', "c^d", "(x)", "100%"),
)
def test_a_cmd_configured_windows_host_runs_structured_commands(value):
    """The public consequence: a WindowsHost with shell='cmd' over an
    args-capable provider could not run a structured command at all --
    it reported success while the child saw carets and backslashes."""
    from hostctl.host._config import HostConfig

    host = HostConfig("windows://node?executor=local&shell=cmd")._create_host()
    code = "import sys; print(ascii(sys.argv[1]))"

    result = host.run((sys.executable, "-c", code, value), check=False, text=True)

    assert result.returncode == 0
    assert result.stdout.strip() == ascii(value)


def test_fish_uses_native_environment_and_boolean_syntax():
    script = FISH.script(
        (("echo", "first"), ShellOperator.AND, ("echo", "second")),
        env={"NAME": "a b"},
    )
    assert script == "set -gx NAME 'a b';echo first; and echo second"


def test_host_builds_shell_from_its_flavour_and_executor():
    ssh = _SSHTransport(SSHConfig("host", shell="powershell"))
    winrm = _WinRMTransport(WinRMConfig("host", username="user", password="x"))

    assert Shell(ssh.shell_flavour, ssh.executor).flavour is POWERSHELL
    assert Shell(winrm.shell_flavour, winrm.executor).flavour is POWERSHELL
    assert isinstance(ssh.executor, SSHExecutor)
    assert isinstance(winrm.executor, (WinRMExecutor, PSRPExecutor))


def test_shell_session_uses_flavour_wrapper_and_provider_spawn():
    class _Process:
        returncode = None

        def __init__(self):
            self.written = ""

        def write(self, value):
            self.written += value

    class _Provider:
        executor_capabilities = frozenset()
        shell_flavour = POWERSHELL

        def __init__(self):
            self.calls = []

        def run(self, command, **options):
            raise AssertionError("session must not call run")

        def spawn(self, *commands, **options):
            self.calls.append((commands, options))
            return _Process()

    provider = _Provider()
    shell = Shell(POWERSHELL, provider)

    result = shell.session(
        ["Write-Output", "a b"],
        cwd=r"C:\Program Files",
        env={"NUMBER": 7},
        encoding="utf-8",
    )

    assert result.process is not None
    assert provider.calls[0][0] == ()
    assert "Set-Location -LiteralPath 'C:\\Program Files'" in result.process.written
    assert "$env:NUMBER='7'" in result.process.written
    assert "'Write-Output' 'a b'" in result.process.written
    assert provider.calls[0][1]["encoding"] == "utf-8"

    result.send(["Write-Output", "c d"], ShellOperator.PIPE, "Out-String")
    assert "'Write-Output' 'c d' | Out-String\n" in result.process.written


def test_shell_session_without_spawn_fails_explicitly():
    shell = Shell(POSIX_SHELL, lambda command: None)
    with pytest.raises(NotImplementedError, match="persistent sessions"):
        shell.session("sh")


class _LifecycleProcess:
    """A process recording the context-manager calls it receives."""

    returncode = None

    def __init__(self):
        self.written = ""
        self.entered = False
        self.exited = False
        self.closed = False

    def write(self, value):
        self.written += value

    def close(self):
        self.closed = True

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.exited = True
        self.close()
        return False


class _LifecycleProvider:
    executor_capabilities = frozenset()

    def __init__(self):
        self.processes = []

    def __call__(self, command, *args, **options):
        raise AssertionError("session must not call the executor")

    def spawn(self, *commands, **options):
        process = _LifecycleProcess()
        self.processes.append(process)
        return process


def test_shell_is_a_context_manager_opening_and_closing_one_session():
    provider = _LifecycleProvider()
    shell = Shell(POSIX_SHELL, provider)

    with shell as session:
        assert isinstance(session, ShellSession)
        session.send("echo hi")

    process = provider.processes[0]
    assert process.entered is True
    assert process.exited is True
    assert process.closed is True
    assert process.written == "echo hi\n"


def test_shell_context_manager_closes_the_session_when_the_body_raises():
    provider = _LifecycleProvider()
    shell = Shell(POSIX_SHELL, provider)

    with pytest.raises(ValueError, match="boom"):
        with shell:
            raise ValueError("boom")

    assert provider.processes[0].closed is True


def test_shell_context_manager_is_reusable_but_not_reentrant():
    provider = _LifecycleProvider()
    shell = Shell(POSIX_SHELL, provider)

    with shell:
        with pytest.raises(RuntimeError, match="active session"):
            with shell:
                pass

    # The failed re-entry must not have left the shell unusable.
    with shell:
        pass
    assert len(provider.processes) == 2


def test_shell_context_manager_without_spawn_fails_explicitly():
    shell = Shell(POSIX_SHELL, lambda command: None)
    with pytest.raises(NotImplementedError, match="persistent sessions"):
        with shell:
            pass


def _recording_shell(**defaults):
    """A shell over a capability-less executor recording rendered scripts."""
    scripts = []

    def execute(command, **options):
        scripts.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    return Shell(POSIX_SHELL, execute, **defaults), scripts


def test_shell_defaults_apply_to_run_when_the_call_omits_them():
    shell, scripts = _recording_shell(cwd="/srv/app", env={"TZ": "UTC"})

    shell.run("pwd")

    assert "cd -- /srv/app&&" in scripts[0]
    assert "export TZ=UTC" in scripts[0]


def test_shell_default_cwd_is_overridden_by_the_call():
    shell, scripts = _recording_shell(cwd="/srv/app")

    shell.run("pwd", cwd="/tmp")

    assert "cd -- /tmp&&" in scripts[0]
    assert "/srv/app" not in scripts[0]


def test_shell_default_env_merges_with_the_call_env_per_key():
    shell, scripts = _recording_shell(env={"TZ": "UTC", "LANG": "C"})

    shell.run("printenv", env={"TZ": "EST"})

    # The per-call key wins; the default-only key survives.
    assert "export TZ=EST" in scripts[0]
    assert "export LANG=C" in scripts[0]
    assert "TZ=UTC" not in scripts[0]


def test_shell_env_can_opt_out_of_the_shell_defaults():
    shell, scripts = _recording_shell(cwd="/srv/app", env={"TZ": "UTC"})

    # `None` declines the shell's defaults. It does not request an empty
    # environment -- nothing is sent, so the host's own environment stands.
    shell.run("pwd", env=None)

    # The shell's environment is dropped...
    assert "export TZ" not in scripts[0]
    # ...but clearing env says nothing about cwd, which still applies.
    assert "cd -- /srv/app&&" in scripts[0]


def test_shell_empty_env_mapping_merges_nothing_and_inherits_the_default():
    shell, scripts = _recording_shell(env={"TZ": "UTC"})

    shell.run("pwd", env={})

    assert "export TZ=UTC" in scripts[0]


def test_shell_session_env_can_opt_out_of_the_shell_defaults():
    provider = _LifecycleProvider()
    shell = Shell(POSIX_SHELL, provider, cwd="/srv/app", env={"TZ": "UTC"})

    shell.session(env=None)

    written = provider.processes[0].written
    assert "export TZ" not in written
    assert "cd -- /srv/app" in written


def test_shell_configure_env_none_drops_the_inherited_default():
    shell, _ = _recording_shell(cwd="/srv/app", env={"TZ": "UTC"})

    derived = shell.configure(env=None)

    assert derived.env is None
    assert derived.cwd == "/srv/app"
    assert shell.env == {"TZ": "UTC"}


def test_shell_configure_layers_defaults_without_mutating_the_original():
    shell, _ = _recording_shell(cwd="/srv/app", env={"TZ": "UTC"})

    derived = shell.configure(env={"EXTRA": "1"}, cwd="/opt")

    assert derived.cwd == "/opt"
    assert derived.env == {"TZ": "UTC", "EXTRA": "1"}
    assert shell.cwd == "/srv/app"
    assert shell.env == {"TZ": "UTC"}


def test_shell_defaults_reach_the_opened_session():
    provider = _LifecycleProvider()
    shell = Shell(POSIX_SHELL, provider, cwd="/srv/app", env={"TZ": "UTC"})

    with shell as session:
        session.send("pwd")

    # The session submits the defaults once, as their own line: there is no
    # payload command to guard with `&&`, and the directory/environment must
    # persist for every later `send` in that shell.
    written = provider.processes[0].written
    assert "cd -- /srv/app" in written
    assert "export TZ=UTC" in written
    assert written.startswith("export TZ=UTC;cd -- /srv/app\n")


def test_host_shell_call_returns_a_configured_shell_and_bare_access_does_not():
    host = LocalConfig()._create_host()
    host.connect()
    try:
        configured = host.shell(cwd="/srv/app", env={"TZ": "UTC"})
        assert configured.cwd == "/srv/app"
        assert configured.env == {"TZ": "UTC"}
        # Bare access stays default-free, and is still usable as a Shell.
        assert host.shell.cwd is None
        assert host.shell.env is None
        assert host.shell.run("echo hi", capture_output=True).returncode == 0
    finally:
        host.close()


def test_shell_flavour_accepts_class_and_registered_string():
    class _Custom(type(POSIX_SHELL)):
        name = "test-custom-shell"

    constructed = shell_flavour(_Custom)
    assert isinstance(constructed, _Custom)
    registered = register_shell_flavour(constructed)
    assert shell_flavour("test-custom-shell") is registered


def test_a_shell_flavour_repr_names_its_type_and_name():
    assert repr(POSIX_SHELL) == "<PosixShellFlavour 'posix'>"
    assert repr(PWSH) == "<PowerShellFlavour 'pwsh'>"
    assert repr(CMD) == "<CmdShellFlavour 'cmd'>"


@pytest.mark.parametrize(
    "build",
    [
        lambda: SSHConfig("h"),
        lambda: SSHConfig("h", shell=PWSH),
        lambda: WinRMConfig("h", username="u"),
        lambda: ContainerConfig("c", shell=BASH),
        lambda: QEMUConfig("d", shell=POWERSHELL),
    ],
    ids=["ssh", "ssh-pwsh", "winrm", "container", "qemu"],
)
def test_a_config_repr_shows_its_flavour_by_name(build):
    assert "object at 0x" not in repr(build())


def test_host_bound_shell_detects_native_cwd_and_env_support():
    """A host-bound Shell must see through the provider's string vocabulary.

    `ExecutorProvider` flattens capability enums to their string values, so
    `Shell` comparing `ExecutorCapability.CWD in ...` against that set was
    always False: the double-render guard never fired and a host with native
    cwd/env still got a rendered `cd`/`export` prefix in the script.
    """
    from hostctl.provider._contracts import ExecutorProvider
    from hostctl.system._kinds import PosixHost

    seen = []

    def execute(command, *args, **options):
        seen.append((command, args, options))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    host = PosixHost(
        executor_providers=(
            ExecutorProvider("native", execute, capabilities=("args", "cwd", "env")),
        ),
        shell=POSIX_SHELL,
    )
    shell = host.shell

    # The vocabularies now agree, so the guard is live.
    assert shell.executor_capabilities == frozenset(("args", "cwd", "env"))
    assert shell._executor_accepts_cwd is True
    assert shell._executor_accepts_env is True

    shell.run(["echo", "hi"], cwd="/tmp/target", env={"K": "V"})
    command, args, options = seen[-1]

    # Native context is forwarded rather than swallowed...
    assert options["cwd"] == "/tmp/target"
    assert options["env"] == {"K": "V"}
    # ...and therefore must not also be rendered into the script text.
    rendered = " ".join([str(command), *(str(item) for item in args)])
    assert "cd " not in rendered
    assert "K=V" not in rendered


def test_shell_capability_vocabulary_is_strings_and_keeps_provider_tokens():
    """Enum members and strings normalize to one string vocabulary.

    Provider-specific tokens with no `ExecutorCapability` member must survive
    the normalization -- flattening toward the enum instead would drop them.
    """

    class _EnumExecutor:
        executor_capabilities = frozenset(
            (ExecutorCapability.ARGS, ExecutorCapability.CWD)
        )

        def __call__(self, command, *args, **options):
            return subprocess.CompletedProcess(command, 0, b"", b"")

    class _StringExecutor:
        executor_capabilities = frozenset(("args", "cwd", "runspace", "manages_status"))

        def __call__(self, command, *args, **options):
            return subprocess.CompletedProcess(command, 0, b"", b"")

    enum_shell = Shell(POSIX_SHELL, _EnumExecutor())
    string_shell = Shell(POSIX_SHELL, _StringExecutor())

    assert enum_shell.executor_capabilities == frozenset(("args", "cwd"))
    assert all(isinstance(item, str) for item in string_shell.executor_capabilities)
    # Non-enum provider tokens are preserved verbatim.
    assert {"runspace", "manages_status"} <= string_shell.executor_capabilities
    # Both vocabularies reach the same conclusion about native cwd.
    assert enum_shell._executor_accepts_cwd is True
    assert string_shell._executor_accepts_cwd is True
    assert enum_shell._executor_accepts_env is False


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
@pytest.mark.parametrize(
    "value",
    ("100%", "a b", 'say "hi"', "c^d", "%OS%", "a!b", "x&y", "a|b", "(x)", "a>b"),
)
def test_cmd_environment_values_round_trip_on_windows(value):
    """The quoted `set "K=V"` form put its own carets into the child.

    cmd does not process carets inside a quoted span, so `100%` arrived as
    `100^%`, `%OS%` still expanded, and a `"` in the value ended the
    assignment early -- leaving the remainder to run as a command.
    """
    code = "import os, sys; print(ascii(os.environ.get('PROBE', '<unset>')))"
    command = CMD.command(((sys.executable, "-c", code),), env={"PROBE": value})

    result = subprocess.run(command.command, capture_output=True, text=True)

    assert result.stdout.strip() == ascii(value)


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
@pytest.mark.parametrize(
    "name", ("a b.txt", "a,b.txt", "a=b.txt", "a%OS%b.txt", "a;b.txt")
)
def test_cmd_builtin_operands_are_not_split_on_windows(tmp_path, name):
    """`del /q a b.txt` deleted `a` and `b.txt` and left the named file.

    cmd splits a builtin's operands on `,`, `;` and `=` as well as whitespace,
    and a caret does not stop that -- only quoting does.
    """
    (tmp_path / name).write_text("target")
    (tmp_path / "a").write_text("collateral")
    (tmp_path / "b.txt").write_text("collateral")
    script = CMD.structured_command(("del", "/q", name))

    subprocess.run(
        f'cmd.exe /d /v:off /s /c "{script}"', cwd=tmp_path, capture_output=True
    )

    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b.txt"]


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="requires cmd.exe")
def test_cmd_echo_still_prints_its_argument_verbatim():
    """`echo` is the builtin that prints quotes instead of consuming them."""
    command = CMD.command((("echo", "a b"),))

    result = subprocess.run(command.command, capture_output=True, text=True)

    assert result.stdout.strip() == "a b"


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None, reason="requires Windows PowerShell"
)
@pytest.mark.parametrize(
    "value",
    (
        'my file" /MIR "z',
        "",
        'q"x',
        "trail sp\\",
        'a\\"b',
        "a b",
        "100%",
        "it's",
        "amp&x",
        "$var",
    ),
)
def test_powershell_structured_arguments_reach_a_native_child_intact(value):
    """PS 5 rebuilds the native command line and mis-quotes what it rebuilds.

    `my file" /MIR "z` arrived as three arguments, one of them `/MIR` --
    robocopy's mirror mode, which deletes files in the destination. An empty
    argument was dropped and a trailing backslash swallowed the next one.
    """
    dump = "import sys; print(sys.argv[1:])"
    command = POWERSHELL.command(((sys.executable, "-c", dump, value, "TAIL"),))

    result = subprocess.run(command.command, capture_output=True, text=True)

    assert result.stdout.strip() == repr([value, "TAIL"])


def test_powershell_7_does_not_add_c_runtime_escaping():
    """pwsh passes native arguments through without PS 5's rewrite."""
    assert PWSH.structured_command(("tool.exe", 'a"b')) == "& 'tool.exe' 'a\"b'"
    assert POWERSHELL.structured_command(("tool.exe", 'a"b')) == "& 'tool.exe' 'a\\\"b'"


def test_fish_quotes_a_trailing_backslash_without_escaping_its_own_quote():
    """fish honours a backslash escape inside single quotes; POSIX does not.

    `shlex.quote` therefore produced 'a\' whose closing quote fish consumed,
    merging the value with the next argument and leaving the remainder as
    fish source to execute.
    """
    backslash = chr(92)

    rendered = FISH.quote("a" + backslash)

    assert rendered == "'a" + backslash * 2 + "'"
    assert FISH.quote("it's") == "'it" + backslash + "'s'"
    assert FISH.quote("") == "''"


def test_a_cwd_guard_covers_every_command_not_just_the_first():
    """`cd X && a; b` ran `b` in the login directory and exited 0."""
    script = POSIX_SHELL.script((("a",), ("b",)), cwd="/srv")

    assert script.startswith("cd ")
    assert "&&" in script
    guarded = script.split("&&", 1)[1]
    assert guarded.startswith("{") and guarded.endswith("}")
    assert "a" in guarded and "b" in guarded


def test_fish_and_cmd_group_with_their_own_block_syntax():
    fish_script = FISH.script((("a",), ("b",)), cwd="/srv")
    assert "begin; a;b; end" in fish_script

    cmd_script = CMD.script((("a",), ("b",)), cwd=r"C:\tmp")
    assert "(a&b)" in cmd_script


def test_redirect_operators_do_not_fuse_with_a_trailing_digit():
    """`tail -n 50 log>>report` read 50 as a file-descriptor number."""
    script = POSIX_SHELL.script(
        (("tail", "-n", "50", "log"), ShellOperator.APPEND, ("report",))
    )

    assert " >> " in script


def test_binary_output_reaches_a_text_stream_untouched():
    """stdout=None means sys.stdout, which cannot take bytes.

    Decoding with errors="strict" killed a completed command whose output
    was not valid UTF-8 -- the binary case the caller asked to pass through.
    """
    import io

    from hostctl.executor import write_output

    buffer = io.BytesIO()
    text_stream = io.TextIOWrapper(buffer, encoding="utf-8")

    payload = bytes([0xFF, 0xFE]) + b" not utf-8"
    write_output(text_stream, payload, encoding=None, errors=None)
    text_stream.flush()

    assert buffer.getvalue() == payload


def test_setting_a_default_on_host_shell_is_refused_not_discarded():
    """`host.shell` is a fresh `Shell` on every access, so `host.shell.env =
    {...}` reached an object discarded at the end of the expression. A shell's
    attributes are read-only; `host.shell(env=...)` is the configuring spelling."""
    host = LocalConfig()._create_host()

    with pytest.raises(AttributeError):
        host.shell.env = {"TZ": "UTC"}

    configured = host.shell(env={"TZ": "UTC"})
    assert configured.env == {"TZ": "UTC"}
    assert host.shell.env is None
    assert isinstance(host.shell, Shell)


def test_host_shell_run_hands_the_provider_what_host_run_does():
    """`Shell.run` rendered the epilogue on its own, so a status-managing
    provider got `exit ...` that ended its runspace before the status marker."""
    from hostctl.provider._contracts import ExecutorProvider
    from hostctl.system._kinds import WindowsHost

    scripts = []

    def execute(script, **options):
        scripts.append(script)
        return subprocess.CompletedProcess(script, 0, b"", b"")

    host = WindowsHost(
        executor_providers=(
            ExecutorProvider(
                "fake", execute, capabilities=("script", "manages_status")
            ),
        )
    )

    host.run("cmd /c exit 3")
    host.shell.run("cmd /c exit 3")

    assert scripts == ["cmd /c exit 3", "cmd /c exit 3"]


def test_host_shell_configured_env_reaches_the_command():
    code = "import os; print(os.environ['HC_A'])"
    result = (
        LocalConfig()
        ._create_host()
        .shell(env={"HC_A": "x"})
        .run((sys.executable, "-c", code), text=True)
    )

    assert result.stdout.strip() == "x"


def test_a_shell_over_an_executor_runs_through_the_executors_argv():
    from hostctl.transports.local._executor import LocalExecutor

    if os.name == "nt":
        shell, text = Shell(POWERSHELL, LocalExecutor()), "Write-Output hi"
    else:
        shell, text = Shell(POSIX_SHELL, LocalExecutor()), "echo hi"

    assert shell.run(text, encoding="utf-8").stdout.strip() == "hi"


def test_a_shell_over_an_executor_embeds_what_the_executor_cannot_carry():
    from hostctl.transports.local._executor import LocalExecutor

    if os.name == "nt":
        shell = Shell(POWERSHELL, LocalExecutor())
        command = "(Get-Location).ProviderPath"
    else:
        shell = Shell(POSIX_SHELL, LocalExecutor())
        command = "pwd"

    result = shell.run(command, cwd=os.getcwd(), encoding="utf-8")

    assert os.path.realpath(result.stdout.strip()) == os.path.realpath(os.getcwd())


def test_a_shell_without_native_env_masks_the_embedded_value_in_errors():
    sent = []

    def fail(command):
        sent.append(command)
        raise subprocess.CalledProcessError(3, command)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        Shell(POSIX_SHELL, fail).run("true", env={"API_TOKEN": "dummy-not-a-secret"})

    assert "dummy-not-a-secret" in sent[0]
    shown = str(caught.value) + repr(caught.value) + str(caught.value.cmd)
    assert "dummy-not-a-secret" not in shown
