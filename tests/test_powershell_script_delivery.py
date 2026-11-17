"""A script reaches PowerShell as plain text and runs, with nothing decoded.

Each case runs a real Windows PowerShell 5.1 (and PowerShell 7 where it is
installed). The measured facts the delivery design rests on:

* `& ([ScriptBlock]::Create(<text>))` inside `-Command` runs the text under any
  execution policy;
* `-Command -` reads stdin itself, so a one-line bootstrap in `-Command` has to
  read the script from stdin instead (`Console.In` is empty under `-Command -`);
* a script that reads stdin data keeps it only when the script is not on stdin.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from hostctl.shell import POWERSHELL
from hostctl.shell._powershell import (
    STDIN_SCRIPT_BOOTSTRAP,
    script_expression,
    text_expression,
)

_EXECUTABLES = [
    name for name in ("powershell.exe", "pwsh") if shutil.which(name) is not None
]

pytestmark = pytest.mark.skipif(
    not _EXECUTABLES, reason="needs Windows PowerShell or PowerShell 7"
)

#: Prints the code points of what it read, so no console code page interferes.
_CODES = '(([int[]][char[]]"{}") -join ",")'

SCRIPTS = {
    "lf": "if ($true) {\n  Write-Output 'multi'\n}\nWrite-Output 'done'\nexit 3",
    "crlf": "if ($true) {\r\n  Write-Output 'multi'\r\n}\r\nWrite-Output 'done'\r\nexit 3",
    "trailing_comment": "Write-Output 'done' # trailing comment\nexit 3",
    "here_string": '$t = @"\nsaid "hi" at 100%\n"@\nWrite-Output $t\nWrite-Output \'done\'\nexit 3',
    "non_ascii": "Write-Output (([int[]][char[]]'h\u00e9 \u00f1 \u2713 \U0001f600') -join ',')\nWrite-Output 'done'\nexit 3",
}

EXPECTED = {
    "lf": ["multi", "done"],
    "crlf": ["multi", "done"],
    "trailing_comment": ["done"],
    "here_string": ['said "hi" at 100%', "done"],
    "non_ascii": ["104,233,32,241,32,10003,32,55357,56832", "done"],
}


def _lines(data: bytes):
    return data.decode("utf-8", "replace").splitlines()


@pytest.mark.parametrize("executable", _EXECUTABLES)
@pytest.mark.parametrize("policy", ("Default", "Restricted", "AllSigned"))
@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_a_script_expression_runs_under_any_execution_policy(executable, policy, name):
    arguments = [executable, "-NoProfile", "-NonInteractive"]
    if executable == "powershell.exe" and policy != "Default":
        arguments += ["-ExecutionPolicy", policy]
    arguments += ["-Command", script_expression(SCRIPTS[name])]

    result = subprocess.run(arguments, capture_output=True, check=False)

    assert result.returncode == 3, result.stderr
    assert _lines(result.stdout) == EXPECTED[name]


@pytest.mark.parametrize("executable", _EXECUTABLES)
@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_the_stdin_bootstrap_reads_a_whole_script(executable, name):
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command"]
        + [STDIN_SCRIPT_BOOTSTRAP],
        input=SCRIPTS[name].encode("utf-8"),
        capture_output=True,
        check=False,
    )

    assert result.returncode == 3, result.stderr
    assert _lines(result.stdout) == EXPECTED[name]


@pytest.mark.parametrize("executable", _EXECUTABLES)
def test_a_script_that_reads_no_stdin_does_not_wait_for_it(executable):
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command"]
        + [script_expression("Write-Output 'no input'")],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == ["no input"]


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None, reason="a Windows command line"
)
def test_a_taken_stdin_keeps_its_data_when_the_script_is_in_the_command_line():
    """The script is arguments, so the channel carries only the caller's data.

    `$input` is empty for a script run this way; it reads `[Console]::In`.
    """
    body = (
        "$n = 0\n"
        "while ($null -ne ($line = [Console]::In.ReadLine())) {\n"
        "  $n += 1; Write-Output ('got ' + $line)\n"
        "}\n"
        "Write-Output ('lines ' + $n)",
    )
    rendered = POWERSHELL.command(body)
    assert rendered.stdin is None

    result = subprocess.run(
        rendered.command,
        input=b"alpha\r\nbeta\r\n",
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == ["got alpha", "got beta", "lines 2"]


@pytest.mark.skipif(shutil.which("cmd.exe") is None, reason="needs cmd.exe")
@pytest.mark.parametrize(
    "login", ("cmd", None), ids=("cmd login shell", "no login shell")
)
def test_a_free_stdin_carries_a_multi_line_script_through_the_flavour(login):
    body = (
        "if ($true) {\n"
        "  Write-Output (([int[]][char[]]'\u00e9\u2713') -join ',')\n"
        "}",
    )
    rendered = POWERSHELL.command(body, login_shell=login, stdin_free=True)
    assert "ReadToEnd" in rendered.command

    result = subprocess.run(
        "cmd.exe /d /c " + rendered.command,
        input=rendered.stdin.encode("utf-8"),
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _lines(result.stdout) == ["233,10003"]


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None or shutil.which("cmd.exe") is None,
    reason="needs Windows PowerShell and cmd.exe",
)
@pytest.mark.parametrize("login", ("cmd", "powershell"))
def test_a_taken_stdin_script_survives_the_login_shell_that_parses_it(login):
    """A hostile value, through the login shell an SSH server would use."""
    value = 'a" & echo INJECTED & "b 100% %OS% $env:OS `x \' ^ !'
    rendered = POWERSHELL.command(("Write-Output " + _quote(value),), login_shell=login)
    if login == "cmd":
        arguments = f"cmd.exe /d /s /c {rendered.command}"
    else:
        arguments = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            rendered.command,
        ]

    result = subprocess.run(arguments, input=b"", capture_output=True, check=False)

    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8", "replace").splitlines() == [value]


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@pytest.mark.parametrize("executable", _EXECUTABLES)
def test_a_text_expression_evaluates_to_its_text(executable):
    values = [
        "",
        "plain",
        "it's",
        "\u2018smart\u2019 quotes",
        'say "hi"',
        "100% %OS%",
        "two\nlines\r\nand a CR\r",
        "C:\\Users\\jos\u00e9\\\u2713 file.txt",
        "emoji \U0001f600 tab\there",
    ]
    script = "\n".join(
        '$v = {}\nWrite-Output (([int[]][char[]]$v) -join ",")'.format(
            text_expression(value)
        )
        for value in values
    )

    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command"]
        + [STDIN_SCRIPT_BOOTSTRAP],
        input=script.encode("utf-8"),
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    got = _lines(result.stdout)
    want = []
    for value in values:
        units = value.encode("utf-16-le")
        want.append(
            ",".join(str(units[i] | units[i + 1] << 8) for i in range(0, len(units), 2))
        )
    assert got == want
