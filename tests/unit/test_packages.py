"""Origin of a kept package in the "Package not replaced" message: paths the integration tests do not reach."""

from __future__ import annotations

from pathlib import Path

from apt_repo_action import config, packages
from apt_repo_action.config import Paths


def test_package_origin(tmp_path: Path) -> None:
    cfg = config.load({"REPO_NAME": "testrepo", "SCAN_DIR": str(tmp_path / "scan")})
    paths = Paths(tmpdir=tmp_path / "tmp", repodir=tmp_path / "repo")

    def origin(p: Path) -> str:
        return packages.package_origin(p, cfg, paths, "https://example.invalid/")

    assert origin(paths.keyring / "k.deb") == "the rebuilt keyring package"
    assert origin(tmp_path / "elsewhere" / "a.deb") == "a.deb"
    # a dir name being a prefix of another one does not count
    assert origin(tmp_path / "scan2" / "a.deb") == "a.deb"


def test_package_origin_relative_scan_dir(tmp_path: Path) -> None:
    cfg = config.load({"REPO_NAME": "r", "SCAN_DIR": "."})
    paths = Paths(tmpdir=tmp_path / "tmp", repodir=tmp_path / "repo")
    assert packages.package_origin(Path("./sub/a.deb"), cfg, paths, "") == "sub/a.deb in scan-dir"
