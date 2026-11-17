"""A script too large for stdin and the cmd.exe line is staged as a text file."""

from __future__ import annotations

import subprocess

import pytest
from pathapi.mempath import MemPath, MemPathBackend

from hostctl.provider._contracts import ExecutorProvider, PathProvider
from hostctl.shell import POWERSHELL
from hostctl.system._kinds import WindowsHost

BIG = "Write-Output 'x'\n" * 1000


class _CmdLogin(ExecutorProvider):
    login_shell = "cmd"


def _host(*, sftp=True, status=0):
    backend = MemPathBackend()
    calls = []
    staged_during_run = []

    def execute(command, *args, **options):
        calls.append((command, options))
        if "GetTempPath" in str(command):
            return subprocess.CompletedProcess(command, 0, "C:\\Temp\\\r\n", "")
        staged_during_run.extend(
            str(path) for path in _listing(backend) if "hostctl-" in str(path)
        )
        return subprocess.CompletedProcess(command, status, "", "")

    def make_path(*parts):
        if not sftp:
            raise NotImplementedError("no file transfer")
        return MemPath(*parts, backend=backend)

    host = WindowsHost(
        executor_providers=(_CmdLogin("fake", execute),),
        path_providers=(PathProvider("memory", make_path),),
        shell=POWERSHELL,
    )
    return host, calls, backend, staged_during_run


def _listing(backend):
    return list(MemPath("/", backend=backend).rglob("*"))


def test_a_script_beyond_stdin_and_the_command_line_runs_from_a_staged_file():
    host, calls, backend, staged = _host()

    result = host.run(BIG, check=False)

    assert result.returncode == 0
    command = calls[-1][0]
    assert len(command) < 600
    assert "ReadAllText" in command and "-File" not in command
    assert "EncodedCommand" not in command and "Base64" not in command
    # The file existed when the command ran, and nothing is left afterwards.
    assert len(staged) == 1 and staged[0].endswith(".tmp")
    assert _listing(backend) == []


def test_the_staged_file_is_removed_when_the_run_fails():
    host, calls, backend, staged = _host(status=3)

    result = host.run(BIG, check=False)

    assert result.returncode == 3 and staged
    assert _listing(backend) == []


def test_the_temp_directory_is_asked_once():
    host, calls, backend, staged = _host()
    host.run(BIG, check=False)
    host.run(BIG, check=False)
    assert sum("GetTempPath" in str(call[0]) for call in calls) == 1


def test_without_sftp_the_refusal_says_so():
    host, calls, backend, staged = _host(sftp=False)

    with pytest.raises(ValueError, match="no SFTP"):
        host.run(BIG, check=False)
