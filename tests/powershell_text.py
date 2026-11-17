"""Read back the script inside a PowerShell command line hostctl rendered."""

from __future__ import annotations

import re
import shlex

_PIECE = re.compile(r"'((?:[^']|'')*)'|\[char\](\d+)")


def evaluate(expression: str) -> str:
    """The text a `text_expression` evaluates to."""
    parts = []
    for match in _PIECE.finditer(expression):
        if match.group(2) is None:
            parts.append(match.group(1).replace("''", "'"))
        else:
            parts.append(chr(int(match.group(2))))
    # `[char]N` is a UTF-16 unit, so an astral character arrives as a pair.
    return "".join(parts).encode("utf-16", "surrogatepass").decode("utf-16")


def script_in(command: object) -> str:
    """The script a rendered PowerShell command runs.

    That is the text expression inside `[ScriptBlock]::Create(...)`, the last
    word of a POSIX login shell's command, or the command itself.
    """
    text = str(command)
    marker = "[ScriptBlock]::Create("
    if marker in text:
        return evaluate(text.split(marker, 1)[1])
    if " -Command " in text:
        return shlex.split(text)[-1]
    return text


_ONE = r"(?:'(?:[^']|'')*'|\[char\]\d+)"
#: A `text_expression`: one literal, or a `(-join(...))` of literals and chars.
TEXT_EXPRESSION = rf"(?:\(-join\({_ONE}(?:,{_ONE})*\)\)|'(?:[^']|'')*')"
