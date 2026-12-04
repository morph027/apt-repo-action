"""Entry point: exit codes, error annotations and cleanup on signals."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from apt_repo_action import __main__ as entry
from apt_repo_action import gha, proc


@pytest.fixture
def no_signal_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() in-process: keep pytest's own signal handling."""
    monkeypatch.setattr(entry, "install_signal_handlers", lambda: None)


def test_usage() -> None:
    assert entry.main([]) == 2
    assert entry.main(["other"]) == 2


@pytest.mark.usefixtures("no_signal_handlers")
def test_unexpected_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(_command: str) -> None:
        raise ValueError("bad\nthing 100%")

    monkeypatch.setattr(entry, "_run", boom)
    assert entry.main(["repo"]) == 1
    captured = capsys.readouterr()
    assert "::error title=Unexpected error::ValueError: bad%0Athing 100%25\n" in captured.out
    assert "Traceback (most recent call last)" in captured.err
    assert "ValueError: bad" in captured.err


@pytest.mark.usefixtures("no_signal_handlers")
def test_missing_tool(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def run(_command: str) -> None:
        proc.run(["apt-repo-action-no-such-tool"])

    monkeypatch.setattr(entry, "_run", run)
    assert entry.main(["import"]) == 127
    assert "::error title=Missing tool::apt-repo-action-no-such-tool not found\n" in capsys.readouterr().out


def test_annotations_are_escaped_and_outputs_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gha.warning("a:b,c%\n", "x\r\n::error::y 100%")
    assert capsys.readouterr().out == "::warning title=a%3Ab%2Cc%25%0A::x%0D%0A::error::y 100%25\n"
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gha.set_outputs(repo_name="r")
    with pytest.raises(gha.ActionFailed):
        gha.set_outputs(dir="d\nkeyring=evil")
    assert (tmp_path / "out").read_text() == "repo-name=r\n"
    assert "::error title=Invalid output::The dir output must not contain line breaks" in capsys.readouterr().out


# --- signals: run the real entry point in a subprocess, the tool it waits for is a stub that sleeps --------------

STUB = """#!/bin/sh
env > "$MARKS/$(basename "$0").env"
echo "$*" >> "$MARKS/$(basename "$0").calls"
case "$(basename "$0")" in
gpgconf) exit 0 ;;
esac
exec sleep 60
"""


def _stub_path(tmp_path: Path, *names: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in names:
        (bin_dir / name).write_text(STUB)
        (bin_dir / name).chmod(0o755)
    return bin_dir


def _run_until(tmp_path: Path, command: str, env: dict[str, str], started: Path, signum: int) -> int:
    # the package is not installed, it runs from src
    src = Path(entry.__file__).resolve().parents[1]
    child = subprocess.Popen(
        [sys.executable, "-m", "apt_repo_action", command],
        env={**env, "PYTHONPATH": str(src)},
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert child.poll() is None, "exited before the stub started"
            assert time.monotonic() < deadline, "stub not started"
            time.sleep(0.05)
        os.kill(child.pid, signum)
        return child.wait(timeout=30)
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_removes_gnupg_home(tmp_path: Path, signum: int) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    scan = tmp_path / "scan"
    scan.mkdir()
    bin_dir = _stub_path(tmp_path, "gpg", "gpgconf")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(tmp),
        "MARKS": str(marks),
        "REPO_NAME": "testrepo",
        "SCAN_DIR": str(scan),
        "SIGNING_KEY": "secret key",
        "SIGNING_KEY_PASSPHRASE": "secret passphrase",
        "PUBLISHED_URL": "https://u:secret-pw@example.invalid/",
        "IMPORT_FROM_REPO": "deb https://u:secret-pw@example.invalid/ repo main",
    }
    code = _run_until(tmp_path, "repo", env, marks / "gpg.calls", signum)
    assert code == 128 + signum
    # gpg --import ran with the gnupg home of the run, which is gone now, after the agent was stopped
    gpg_env = (marks / "gpg.env").read_text()
    gnupghome = next(line.split("=", 1)[1] for line in gpg_env.splitlines() if line.startswith("GNUPGHOME="))
    assert Path(gnupghome).parent.parent == tmp
    assert not Path(gnupghome).exists()
    assert (marks / "gpgconf.calls").read_text() == "--kill all\n--remove-socketdir\n"
    # the secrets are not inherited by children
    for name in ("SIGNING_KEY", "PUBLISHED_URL", "IMPORT_FROM_REPO"):
        assert name not in gpg_env
    assert "secret" not in gpg_env


def test_sigterm_removes_mirror_work_dir(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    # a deb line without architecture asks dpkg for the default one, the stub keeps the import running
    bin_dir = _stub_path(tmp_path, "dpkg")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "MARKS": str(marks),
        "IMPORT_FROM_REPO": "deb https://example.invalid/ repo main",
    }
    code = _run_until(tmp_path, "import", env, marks / "dpkg.calls", signal.SIGTERM)
    assert code == 143
    # the URLs (may contain passwords) are not inherited by children
    assert "IMPORT_FROM_REPO=" not in (marks / "dpkg.env").read_text()
    # the import dir (output) stays, the mirror work dir is removed
    assert [p.name.split(".")[0] for p in runner_temp.iterdir()] == ["apt-repo-action-import"]
