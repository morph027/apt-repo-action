"""Non-UTF-8 bytes in subprocess output and files are passed through unchanged, they must not fail the run."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apt_repo_action import debs, gha, packages, proc
from apt_repo_action import reprepro_conf as rc

needs_dpkg = pytest.mark.skipif(shutil.which("dpkg-deb") is None, reason="dpkg-deb not installed")

LATIN1_MAINTAINER = "J\xf6rg M\xfcller <j@example.invalid>".encode("latin-1")


def make_latin1_deb(tmp_path: Path, arch: str = "amd64") -> Path:
    root = tmp_path / "build"
    (root / "DEBIAN").mkdir(parents=True)
    (root / "DEBIAN" / "control").write_bytes(
        b"Package: legacy\nVersion: 1.0\nArchitecture: "
        + arch.encode()
        + b"\nMaintainer: "
        + LATIN1_MAINTAINER
        + b"\nDescription: caf\xe9 \xff\n"
    )
    dest = tmp_path / "debs"
    dest.mkdir()
    deb = dest / f"legacy_1.0_{arch}.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", root, deb], check=True, capture_output=True)
    return deb


@needs_dpkg
def test_latin1_control_fields(tmp_path: Path) -> None:
    deb = make_latin1_deb(tmp_path)
    assert debs.field(deb, "Package") == "legacy"
    assert debs.field(deb, "architecture") == "amd64"
    # the raw bytes survive (surrogateescape), e.g. when passed on as an argument
    assert debs.field(deb, "Maintainer").encode("utf-8", "surrogateescape") == LATIN1_MAINTAINER
    fields = debs.control_or_none(deb)
    assert fields is not None
    assert debs.get(fields, "VERSION") == "1.0"
    assert packages.detect_architectures([deb.parent]) == ["amd64"]


def test_control_or_none_on_broken_deb(tmp_path: Path) -> None:
    if shutil.which("dpkg-deb") is None:
        pytest.skip("dpkg-deb not installed")
    broken = tmp_path / "broken_1.0_all.deb"
    broken.write_bytes(b"not a deb")
    assert debs.control_or_none(broken) is None
    # detection fails the run (dpkg-deb shows the error)
    with pytest.raises(gha.ActionFailed):
        packages.detect_architectures([tmp_path])


@pytest.mark.parametrize("text", [True, False])
def test_failure_output_is_decoded_text(text: bool, capfdbinary: pytest.CaptureFixture[bytes]) -> None:
    script = "import sys; sys.stdout.buffer.write(b'out \\xf6\\n'); sys.stderr.buffer.write(b'err\\n'); sys.exit(3)"
    sys.stdout.reconfigure(errors="surrogateescape")  # type: ignore[union-attr] - like __main__.main
    with pytest.raises(gha.ActionFailed) as exc:
        proc.run([sys.executable, "-c", script], capture=True, text=text)
    assert exc.value.code == 3
    gha.flush()
    out = capfdbinary.readouterr().out
    assert b"out \xf6\nerr\n" in out
    assert b"b'" not in out


def test_conf_edits_keep_arbitrary_bytes(tmp_path: Path) -> None:
    path = tmp_path / "distributions"
    original = (
        b"# caf\xe9 \xff\xfe\nOrigin: J\xf6rg\nCodename: repo\nComponents: main\nArchitectures: amd64\n"
        b"Description: \xed\xa0\x80 \xc3\xa9\n"
    )
    path.write_bytes(original.replace(b"\n", b"\r\n"))
    rc.set_signwith(path, "ABCDEF")
    assert path.read_bytes() == original + b"SignWith: ABCDEF\n"
    rc.set_signwith(path, "")
    # CRLF is written as LF, all bytes survive
    assert path.read_bytes() == original
