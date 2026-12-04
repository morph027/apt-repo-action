"""Subprocess helpers (argument lists only, never a shell) and signal handling around cleanups."""

from __future__ import annotations

import contextlib
import signal
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import FrameType

from . import gha

type Arg = str | Path

# arbitrary bytes pass through: non-UTF-8 bytes become lone surrogates and are encoded back unchanged when written
# with the same error handler
ENCODING = "utf-8"
ERRORS = "surrogateescape"

# runner cancellation sends SIGINT, then SIGTERM; timeouts and a closed terminal end in SIGTERM/SIGHUP
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def signals_deferred() -> Iterator[None]:
    """SIGINT/SIGTERM/SIGHUP cannot interrupt the block (e.g. a cleanup): they are recorded and the first one is
    raised again after it, with the previous handlers. A no-op outside of the main thread (signal handlers can only
    be set there)."""
    received: list[int] = []

    def record(signum: int, _frame: FrameType | None) -> None:
        received.append(signum)

    try:
        previous = {sig: signal.signal(sig, record) for sig in SIGNALS}
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)
        if received:
            signal.raise_signal(received[0])


class MissingTool(FileNotFoundError):
    """An executable is not installed (exit code 127)."""

    def __init__(self, name: str) -> None:
        super().__init__(2, "command not found", name)
        self.name = name


@contextlib.contextmanager
def spawning(args: Sequence[Arg]) -> Iterator[None]:
    """Turn the FileNotFoundError of a missing executable (not of e.g. a missing cwd) into MissingTool."""
    try:
        yield
    except FileNotFoundError as exc:
        if args and exc.filename == str(args[0]):
            raise MissingTool(str(args[0])) from exc
        raise


def exit_code(returncode: int) -> int:
    """The exit code of a command as a shell reports it: 128+N for a child killed by signal N."""
    return 128 - returncode if returncode < 0 else returncode


def decode(data: str | bytes | None) -> str:
    """Captured output as text, raw bytes decoded like the text mode of :func:`run`."""
    if data is None:
        return ""
    return data if isinstance(data, str) else data.decode(ENCODING, ERRORS)


def run(
    args: Sequence[Arg],
    *,
    check: bool = True,
    capture: bool = False,
    stderr_to_stdout: bool = False,
    show_stderr: bool = False,
    input: str | bytes | None = None,
    cwd: Arg | None = None,
    env: Mapping[str, str] | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run a command.

    Without ``capture`` stdout/stderr are inherited (shown in the job log), with ``show_stderr`` only stdout is
    captured. With ``check`` a non-zero exit aborts the run with the exit code of the command (128+N if it was killed
    by signal N). ``input`` is passed via stdin (use it for secrets, never put them into ``args``). ``env`` replaces the
    environment (default: inherited). Text mode decodes with ``surrogateescape``, so non-UTF-8 output (e.g. a Latin-1
    Maintainer) does not fail the run.
    """
    gha.flush()
    if isinstance(input, bytes):
        text = False
    argv = [str(a) for a in args]
    stderr = subprocess.PIPE if capture and not show_stderr else None
    with spawning(argv):
        result = subprocess.run(
            argv,
            check=False,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if stderr_to_stdout else stderr,
            input=input,
            cwd=cwd,
            env=env,
            encoding=ENCODING if text else None,
            errors=ERRORS if text else None,
        )
    if check and result.returncode != 0:
        if capture:
            # show what the command said, it is not visible otherwise
            for data in (result.stdout, result.stderr):
                if data:
                    gha.echo(decode(data).rstrip("\n"))
        if result.returncode < 0:
            # like a shell's job status report ("Killed", "Terminated")
            with contextlib.suppress(ValueError):
                print(f"{argv[0]}: killed by {signal.Signals(-result.returncode).name}", file=sys.stderr, flush=True)
        raise gha.ActionFailed(exit_code(result.returncode))
    return result


def output(args: Sequence[Arg], **kwargs) -> str:
    """Run a command and return its stdout (text). Fails the run on a non-zero exit unless ``check=False``."""
    return run(args, capture=True, **kwargs).stdout
