"""Removal of db entries without pool file (the integration tests cover the plain case)."""

from __future__ import annotations

from pathlib import Path

import pytest

from apt_repo_action import config, packages, proc, repo
from apt_repo_action.config import Paths
from apt_repo_action.reprepro import Reprepro


def make(tmp_path: Path) -> Reprepro:
    cfg = config.load({"REPO_NAME": "r"})
    reprepro = Reprepro(cfg, Paths(tmpdir=tmp_path, repodir=tmp_path / "out"))
    (reprepro.basedir / "db").mkdir(parents=True)
    return reprepro


# bug: name/version were taken from the pool file name, which has no epoch
def test_remove_missing_uses_db_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reprepro = make(tmp_path)
    present = reprepro.basedir / "pool/main/h/hello/hello_1.0_amd64.deb"
    present.parent.mkdir(parents=True)
    present.touch()
    listing = (
        "pool/main/g/gone/gone_1.0_amd64.deb\tmain\tamd64\tdeb\tgone\t1:1.0\n"
        "pool/main/h/hello/hello_1.0_amd64.deb\tmain\tamd64\tdeb\thello\t1.0\n"
    )
    monkeypatch.setattr(proc, "output", lambda _args: listing)
    calls: list[list[str]] = []
    monkeypatch.setattr(proc, "run", lambda args: calls.append([str(a) for a in args]))
    reprepro.remove_missing()
    assert len(calls) == 1
    assert calls[0][-4:] == ["-v", "remove", "r", "gone=1:1.0"]
    assert calls[0][3:9] == ["-C", "main", "-A", "amd64", "-T", "deb"]


# bug: a db entry without pool file counted as present, then the cleanup removed it and the rebuild was lost
def test_missing_entries_removed_before_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    class Stop(Exception):
        pass

    def collect(*_args: object) -> list[Path]:
        order.append("collect")
        raise Stop

    for name in ("_prepare_config", "_update_config", "_signwith"):
        monkeypatch.setattr(repo, name, lambda *_args: None)
    monkeypatch.setattr(repo, "_architectures", lambda _cfg: ([], []))
    monkeypatch.setattr(Reprepro, "remove_missing", lambda _self: order.append("remove_missing"))
    monkeypatch.setattr(packages, "collect", collect)
    cfg = config.load({"REPO_NAME": "r", "ALLOW_UNSIGNED": "true"})
    with pytest.raises(Stop):
        repo._publish(cfg, Paths(tmpdir=tmp_path, repodir=tmp_path / "out"), None, [], None)  # type: ignore[arg-type]
    assert order == ["remove_missing", "collect"]
