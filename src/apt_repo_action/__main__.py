"""Entry point: ``python -m apt_repo_action repo|import``."""

from __future__ import annotations

import signal
import sys
import traceback
from types import FrameType

from . import gha, proc


def _on_signal(signum: int, _frame: FrameType | None) -> None:
    """Exit with 128+N on signal N after the finally/with cleanups (gnupg home incl. its gpg-agent, work dirs) ran.
    Further signals are ignored, so they cannot abort the cleanup."""
    for sig in proc.SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def install_signal_handlers() -> None:
    for sig in proc.SIGNALS:
        signal.signal(sig, _on_signal)


def _run(command: str) -> None:
    if command == "repo":
        from . import repo

        repo.main()
    else:
        from . import mirror

        mirror.main()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("repo", "import"):
        print("usage: python -m apt_repo_action repo|import", file=sys.stderr)
        return 2
    # bytes that are no valid UTF-8 (e.g. from package metadata) are printed unchanged
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="surrogateescape")  # type: ignore[union-attr]
    install_signal_handlers()
    try:
        _run(args[0])
    except gha.ActionFailed as exc:
        gha.flush()
        return exc.code
    except proc.MissingTool as exc:
        gha.error("Missing tool", f"{exc.name} not found")
        gha.flush()
        return 127
    except Exception as exc:
        gha.error("Unexpected error", f"{type(exc).__name__}: {exc}")
        gha.flush()
        traceback.print_exc()
        sys.stderr.flush()
        return 1
    gha.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
