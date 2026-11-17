"""Scripts reach a real Windows PowerShell 5.1 host as plain text and run.

Skipped unless `HOSTCTL_TEST_LIVE_SSH_HOST` (a host whose login shell is cmd.exe,
with `HOSTCTL_TEST_LIVE_SSH_USER` and `HOSTCTL_TEST_LIVE_SSH_KEY`) and/or `HOSTCTL_TEST_LIVE_WINRM_HOST` (a name Kerberos
accepts, current Windows user) is set. Every script only reads state or writes
under one temporary directory it removes.
"""

from __future__ import annotations

import os
import subprocess
import uuid

import pytest

SSH_HOST = os.environ.get("HOSTCTL_TEST_LIVE_SSH_HOST")
WINRM_HOST = os.environ.get("HOSTCTL_TEST_LIVE_WINRM_HOST")

CODES = "(([int[]][char[]]{}) -join ',')"
HOSTILE = 'a" & echo INJECTED & "b 100% %OS% ^ $env:OS `x \' !'


def _codes(text: str) -> str:
    units = text.encode("utf-16-le")
    return ",".join(str(units[i] | units[i + 1] << 8) for i in range(0, len(units), 2))


def _q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


SCRIPTS = {
    "one_line": ("Write-Output 'hi'", ["hi"]),
    "multi_lf": (
        "if ($true) {\n  Write-Output 'multi'\n}\nWrite-Output 'done'",
        ["multi", "done"],
    ),
    "multi_crlf": (
        "if ($true) {\r\n  Write-Output 'multi'\r\n}\r\nWrite-Output 'done'",
        ["multi", "done"],
    ),
    "here_string_non_ascii": (
        '$t = @"\nsaid "hi" at 100%\n"@\nWrite-Output $t\n'
        "Write-Output (([int[]][char[]]'\u00f1\u20ac') -join ',')",
        ['said "hi" at 100%', "241,8364"],
    ),
    "hostile": (
        "$v = " + _q(HOSTILE) + "\nWrite-Output (([int[]][char[]]$v) -join ',')",
        [_codes(HOSTILE)],
    ),
}

# Past what a Windows OpenSSH server hands PowerShell on stdin (4096 bytes).
BIG = (
    "$x = 0\n"
    + "$x += 1; # padding padding padding padding\n" * 5000
    + "Write-Output $x",
    ["5000"],
)


def _lines(out) -> list:
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    return out.splitlines()


def _ssh_host():
    from pathapi import WindowsPathname

    from hostctl.shell import POWERSHELL
    from hostctl.transports.ssh._config import SSHConfig

    key = os.environ.get("HOSTCTL_TEST_LIVE_SSH_KEY")
    return SSHConfig(
        SSH_HOST,
        username=os.environ.get("HOSTCTL_TEST_LIVE_SSH_USER"),
        client_keys=[os.path.expanduser(key)] if key else None,
        shell=POWERSHELL,
        pathname=WindowsPathname,
        login_shell="cmd",
        connect_options={"agent_path": None},
    )._create_host()


@pytest.fixture(scope="module")
def ssh_host():
    if not SSH_HOST:
        pytest.skip("set HOSTCTL_TEST_LIVE_SSH_HOST to a Windows host over ssh")
    host = _ssh_host()
    yield host
    host.close()


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_ssh_cmd_login_runs_plain_text(ssh_host, name):
    script, expected = SCRIPTS[name]
    result = ssh_host.run(script, check=False, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == expected


def _staged_files(host) -> list:
    result = host.run(
        "Get-ChildItem ([IO.Path]::GetTempPath()) -Filter 'hostctl-*.tmp' "
        "| ForEach-Object Name",
        check=False,
        encoding="utf-8",
        timeout=60,
    )
    return _lines(result.stdout)


def test_ssh_a_200k_script_is_staged_and_removed(ssh_host):
    before = _staged_files(ssh_host)
    result = ssh_host.run(BIG[0], check=False, encoding="utf-8", timeout=180)
    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == BIG[1]
    assert _staged_files(ssh_host) == before


def test_ssh_a_staged_script_keeps_non_ascii_and_caller_stdin(ssh_host):
    script = (
        "# " + "padding " * 2000 + "\n"
        "Write-Output (([int[]][char[]]'ñ€') -join ',')\n"
        "Write-Output ('stdin ' + [Console]::In.ReadToEnd().Trim())"
    )
    result = ssh_host.run(
        script, input="data\n", check=False, encoding="utf-8", timeout=180
    )
    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == ["241,8364", "stdin data"]


def test_ssh_a_failing_staged_script_leaves_no_file(ssh_host):
    before = _staged_files(ssh_host)
    script = "# " + "padding " * 2000 + "\nWrite-Error 'boom'\nexit 9"
    result = ssh_host.run(script, check=False, encoding="utf-8", timeout=180)
    assert result.returncode == 9
    assert _staged_files(ssh_host) == before


def test_ssh_cmd_login_keeps_caller_stdin(ssh_host):
    script = (
        "$n = 0\nwhile ($null -ne ($l = [Console]::In.ReadLine())) {\n"
        "  $n += 1; Write-Output ('got ' + $l)\n}\nWrite-Output ('lines ' + $n)"
    )
    result = ssh_host.run(
        script, input="alpha\nbeta\n", check=False, encoding="utf-8", timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == ["got alpha", "got beta", "lines 2"]


def test_ssh_exit_status_and_plain_stderr(ssh_host):
    result = ssh_host.run(
        "Write-Error 'boom'; exit 7", check=False, encoding="utf-8", timeout=120
    )
    assert result.returncode == 7
    assert "boom" in result.stderr and "CLIXML" not in result.stderr


def test_native_winrm_runs_a_200k_script(native):
    result = native.run_ps(BIG[0])
    assert result.status_code == 0, result.std_err
    assert _lines(result.std_out) == BIG[1]


@pytest.fixture(scope="module")
def native():
    if not WINRM_HOST:
        pytest.skip("set HOSTCTL_TEST_LIVE_WINRM_HOST for the native WinRM leg")
    from hostctl.transports.winrm._native import NativeWinRMSession

    return NativeWinRMSession(WINRM_HOST, timeout=120, transport="kerberos")


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_native_winrm_runs_plain_text(native, name):
    script, expected = SCRIPTS[name]
    result = native.run_ps(script)
    assert result.status_code == 0, result.std_err
    assert _lines(result.std_out) == expected


def test_a_path_backend_round_trips_over_ssh(ssh_host):
    """Non-ASCII content and a non-ASCII name; readlink; a missing file."""
    from hostctl.transports.winrm._path import WinRMPathBackend

    def run_script(script, check=False, encoding="utf-8", **_):
        return ssh_host.run(script, check=False, encoding=encoding, timeout=120)

    backend = WinRMPathBackend(run_script, max_script_bytes=3_500)
    root = "C:\\Windows\\Temp\\hostctl-live-" + uuid.uuid4().hex[:8]
    backend.mkdir(root)
    try:
        target = root + "\\it's 100% \u00f1\u20ac.bin"
        data = bytes(range(256)) * 40 + "\u00f1\u20ac".encode("utf-8")
        backend.write_bytes(target, data)
        assert backend.read_bytes(target) == data
        with pytest.raises(FileNotFoundError):
            backend.read_bytes(root + "\\missing.bin")
        with pytest.raises(OSError):
            backend.readlink(target)
        link = root + "\\link ñ"
        backend.symlink(link, target)
        assert backend.readlink(link) == target
    finally:
        for name in ("link \u00f1", "it's 100% \u00f1\u20ac.bin"):
            backend.unlink(root + "\\" + name, missing_ok=True)
        backend.rmdir(root)
