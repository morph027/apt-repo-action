from __future__ import annotations

import os

import pytest

from apt_repo_action import config, gha, repo


def load(**env: str) -> config.Config:
    return config.load({"REPO_NAME": "testrepo", **env})


def test_secrets_not_in_repr() -> None:
    cfg = load(SIGNING_KEY="the-key", SIGNING_KEY_PASSPHRASE="the-passphrase")
    assert cfg.signing_key == "the-key"
    assert "the-key" not in repr(cfg)
    assert "the-passphrase" not in repr(cfg)


def test_repo_main_removes_secrets_from_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNING_KEY", "the-key")
    monkeypatch.setenv("SIGNING_KEY_PASSPHRASE", "the-passphrase")
    seen: list[config.Config] = []

    def run(cfg: config.Config, _paths: config.Paths) -> None:
        seen.append(cfg)
        assert "SIGNING_KEY" not in os.environ
        assert "SIGNING_KEY_PASSPHRASE" not in os.environ

    monkeypatch.setattr(repo, "_run", run)
    monkeypatch.setattr(repo, "_make_paths", lambda: None)
    monkeypatch.setenv("REPO_NAME", "testrepo")
    repo.main()
    assert seen[0].signing_key == "the-key"
    assert seen[0].signing_key_passphrase == "the-passphrase"


def test_repo_main_removes_secrets_also_if_load_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNING_KEY", "the-key")
    monkeypatch.delenv("REPO_NAME", raising=False)
    monkeypatch.setattr(repo, "_make_paths", lambda: None)
    with pytest.raises(gha.ActionFailed):
        repo.main()
    assert "SIGNING_KEY" not in os.environ


# bug: an empty name or one with "/" escaped the reprepro state dir
@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../x", "a b", "a\tb", "a\x00b"])
def test_invalid_repo_name(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(gha.ActionFailed):
        config.load({"REPO_NAME": name})
    assert "::error title=Invalid repo-name::" in capsys.readouterr().out


def test_components_and_architectures_all_lines() -> None:
    cfg = load(COMPONENTS="main\ncontrib  extra\n", ARCHITECTURES=" amd64\narm64 ")
    assert cfg.components == ("main", "contrib", "extra")
    assert cfg.architectures == ("amd64", "arm64")
    assert load(COMPONENTS=" \n ").components == ("main",)
