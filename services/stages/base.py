"""Shared plumbing for the headless stage functions.

Every stage in this package follows the same contract:

    run(<inputs>, *, <options>, log=None) -> <outputs>

It takes plain values, returns plain values, raises StageError for the failures
a user is meant to read, and reports progress by calling `log(line)` — never by
emitting a Qt signal or touching a widget. A QThread wrapper in ui/nodes/ adapts
that to the canvas; a CLI (`python -m services.stages`) adapts it to a shell.
Nothing here may import PySide6.
"""
from __future__ import annotations

import subprocess
from typing import Callable, Optional

# What a stage calls to report a line of progress.
LogFn = Callable[[str], None]


class StageError(RuntimeError):
    """A failure worth showing the user verbatim.

    Raised for the expected problems — missing input, tool not found, a
    subprocess that exited non-zero. Bugs keep raising whatever they raise;
    callers that catch StageError separately can tell the two apart.
    """


def logger(log: Optional[LogFn]) -> LogFn:
    """Normalise an optional callback into one that is always callable."""
    return log if log is not None else lambda _line: None


def stream(cmd: list[str], log: LogFn, cwd: str | None = None) -> int:
    """Run cmd, forwarding merged stdout/stderr line by line, return its code.

    Lines are forwarded as they arrive rather than collected, so a long stage
    reports progress while it runs. CREATE_NO_WINDOW keeps a console tool from
    flashing a window over the app on Windows (a no-op elsewhere).

    Decoding is utf-8 with errors="replace", not the default. text=True alone
    decodes with the locale encoding under *strict* errors — cp1252 on Windows,
    which has no mapping for 0x81/0x8d/0x8f/0x90/0x9d — so one such byte from a
    chatty tool raises UnicodeDecodeError mid-iteration and fails the stage for
    a reason that has nothing to do with the work. utf-8 is also what these
    tools actually emit: it is why usd-packager's "Done —" used to arrive as
    "Done â€”".
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        log(line.rstrip())
    proc.wait()
    return proc.returncode
