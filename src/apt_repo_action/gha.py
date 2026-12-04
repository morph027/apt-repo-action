"""GitHub Actions workflow commands (annotations) and step outputs."""

from __future__ import annotations

import os
import sys
from typing import NoReturn


class ActionFailed(Exception):
    """Abort the run with an exit code."""

    def __init__(self, code: int = 1) -> None:
        super().__init__(code)
        self.code = code


def echo(line: str = "") -> None:
    """Print a line to stdout and flush, so it stays in order with the output of subprocesses."""
    print(line, flush=True)


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotate(level: str, title: str, message: str) -> None:
    """Print a workflow command, e.g. ``::warning title=<title>::<message>``. Title and message are escaped (``%``,
    CR, LF, in the title also ``:`` and ``,``), so any text stays one annotation and cannot inject commands."""
    echo(f"::{level} title={_escape_property(title)}::{_escape_data(message)}")


def notice(title: str, message: str) -> None:
    annotate("notice", title, message)


def warning(title: str, message: str) -> None:
    annotate("warning", title, message)


def error(title: str, message: str) -> None:
    annotate("error", title, message)


def fail(title: str, message: str, code: int = 1) -> NoReturn:
    """Print an error annotation and abort the run."""
    error(title, message)
    raise ActionFailed(code)


def set_outputs(**outputs: str) -> None:
    """Append ``key=value`` lines to ``$GITHUB_OUTPUT`` (no-op if unset).

    Keyword names use ``_`` for ``-`` (``repo_name`` -> ``repo-name``). A value with CR or LF fails the run (it
    would end the line and could set other outputs).
    """
    for key, value in outputs.items():
        if "\r" in value or "\n" in value:
            fail("Invalid output", f"The {key.replace('_', '-')} output must not contain line breaks: {value!r}")
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8", errors="surrogateescape") as fh:
        for key, value in outputs.items():
            fh.write(f"{key.replace('_', '-')}={value}\n")


def flush() -> None:
    sys.stdout.flush()
    sys.stderr.flush()
