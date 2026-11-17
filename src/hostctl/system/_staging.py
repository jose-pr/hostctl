"""Stage a script too large for stdin and the command line as a remote file."""

from __future__ import annotations

import contextvars
import typing
import uuid

from ..exceptions import OperationNotStartedError

#: Where `_execute_command_line` finds the staged script, set around one dispatch.
STAGE_PATH: "contextvars.ContextVar[typing.Optional[str]]" = contextvars.ContextVar(
    "hostctl_stage_path", default=None
)


def stage_script(
    host: typing.Any, script: str, reason: str
) -> typing.Tuple[typing.Any, str]:
    """Write `script` to a random file in the target's temp directory.

    The directory is asked of the target, once per host. The file is read back
    as text by the command (never run with `-File`) and removed by it before
    the script starts. Returns the path object and its remote spelling. Raises `ValueError(reason + ...)` when the target offers
    no file transfer to write it with.
    """
    temp = getattr(host, "_stage_directory", None)
    if temp is None:
        result = host.run(
            "[IO.Path]::GetTempPath()", encoding="utf-8", check=True, timeout=60
        )
        temp = result.stdout.strip()
        host._stage_directory = temp
    location = temp + "hostctl-" + uuid.uuid4().hex + ".tmp"
    try:
        path = host.path(location)
        path.write_bytes(script.encode("utf-8"))
    except (NotImplementedError, OperationNotStartedError) as exc:
        raise ValueError(
            f"{reason}, and the target offers no SFTP to stage it as a file"
        ) from exc
    return path, location
