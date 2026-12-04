"""Keyring version decision and package config edge cases the integration tests do not reach."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from apt_repo_action import config, keyring, proc

T2020 = 1577836800  # 2020-01-01 00:00:00 UTC
T2021 = 1609459200  # 2021-01-01 00:00:00 UTC


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1:2020-01-01", (1, T2020)),
        ("1:2020-01-01.000000", (1, T2020)),
        ("2:2021-01-01.000001", (2, T2021 + 1)),
        ("0:2020-01-01.120000", (0, T2020 + 12 * 3600)),
        ("1:2000-02-29", (1, 951782400)),
        ("1:1900-02-29", None),
        ("1:2020-04-31", None),
        ("1:2020-13-01", None),
        ("1:2020-01-01.240000", None),
        ("1:2020-01-01.000060", None),
        ("1:2020-01-01.000000\n", None),
        ("1:2020-01-01.000000-1", None),
        ("1:2020-01-01.0000", None),
        ("2020-01-01.000000", None),
        ("1:1577836800", None),
        # outside of the years 1-9999: another format
        ("1:0000-01-01", None),
    ],
)
def test_parse_version(version: str, expected: tuple[int, int] | None) -> None:
    assert keyring.parse_version(version) == expected


def full(d: keyring.Decision) -> str:
    return f"{d.deb_epoch}:{d.version}"


def never(_v: str = "") -> bool:
    return False


def fail_call() -> bool:
    raise AssertionError("must not be called")


def test_foreign_version_format() -> None:
    # former unix timestamp versions (no epoch) are lower than epoch 1: no notice, the keys are not compared
    d = keyring.decide_version(T2020, "1577836800", fail_call, never)
    assert (full(d), d.notice) == ("1:2020-01-01.000000", None)
    d = keyring.decide_version(T2020, "1:zzz", fail_call, never)
    assert full(d) == "2:2020-01-01.000000"
    assert d.notice is not None
    assert d.notice[0] == "Keyring epoch raised"
    # year 0 is another format too (lower here, so no epoch raise)
    assert full(keyring.decide_version(T2020, "1:0000-01-01", fail_call, never)) == "1:2020-01-01.000000"


def test_no_bump_beyond_9999_raises_epoch() -> None:
    d = keyring.decide_version(T2020, "1:9999-12-31.235959", lambda: False, never)
    assert full(d) == "2:2020-01-01.000000"
    assert d.notice is not None and d.notice[0] == "Keyring epoch raised"


def test_collision_loop() -> None:
    taken = {"2021-01-01.000001", "2021-01-01.000002"}
    d = keyring.decide_version(T2021, "1:2021-01-01.000000", lambda: False, taken.__contains__)
    assert full(d) == "1:2021-01-01.000003"
    assert d.time == T2021 + 3
    assert d.notice is not None and d.notice[1].endswith(", using 1:2021-01-01.000003.")
    # also without notice
    d = keyring.decide_version(T2021, "0:2020-01-01.000000", fail_call, {"2021-01-01.000000"}.__contains__)
    assert full(d) == "1:2021-01-01.000001"


DOLLAR_WARNING = (
    '::warning title=Keyring metadata::{} contains "$", which nfpm expands as an environment variable (with a minimal '
    'environment, mostly to an empty string). Avoid "$" in maintainer, homepage, repo-name and keyring-name.\n'
)


@pytest.mark.skipif(not (shutil.which("nfpm") and shutil.which("dpkg-deb")), reason="needs nfpm and dpkg-deb")
def test_nfpm_package_does_not_leak_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # nfpm expands $NAME/${NAME} in some fields: no variable of the job ends up in the package, a warning per input
    monkeypatch.setenv("FAKE_SECRET", "s3cr3t")
    cfg = config.load(
        {
            "REPO_NAME": "r$FAKE_SECRET",
            "KEYRING_NAME": "r",
            "MAINTAINER": "A # b ${FAKE_SECRET} $$ $FAKE_SECRET <a@b>",
            "HOMEPAGE": "https://example.org/$FAKE_SECRET?q=#x",
            "SECTION": "a: b",
            "PRIORITY": "- c",
            "NFPM": shutil.which("nfpm") or "",
        }
    )
    decision = keyring.Decision(1, "2021-01-01.000000", T2021)
    (tmp_path / "trusted.gpg.d").mkdir()
    (tmp_path / "trusted.gpg.d" / "r-keyring-1.gpg").write_bytes(b"key")
    keyring.warn_dollar_inputs(cfg)
    assert capsys.readouterr().out == "".join(DOLLAR_WARNING.format(n) for n in ("maintainer", "homepage", "repo-name"))
    (tmp_path / "nfpm.yaml").write_text(keyring.nfpm_config(cfg, decision, ["r-keyring-1.gpg"]))
    proc.run(
        [cfg.nfpm, "package", "--config", "nfpm.yaml", "--packager", "deb", "--target", "r.deb"],
        cwd=tmp_path,
        env=keyring.nfpm_env(),
        capture=True,
    )
    deb = tmp_path / "r.deb"
    fields = proc.output(["dpkg-deb", "-f", deb])
    assert "s3cr3t" not in deb.read_bytes().decode("latin-1")
    assert "s3cr3t" not in fields
    control = dict(line.split(": ", 1) for line in fields.splitlines())
    assert control["Package"] == "r-keyring"
    assert control["Version"] == "1:2021-01-01.000000"
    assert control["Homepage"] == "https://example.org/?q=#x"
    assert control["Description"] == "r keyring"
    assert (control["Section"], control["Priority"]) == ("a: b", "- c")
    assert proc.output(["dpkg-deb", "-c", deb]).rstrip("\n").endswith("./etc/apt/trusted.gpg.d/r-keyring-1.gpg")


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"REPO_NAME": "r", "MAINTAINER": "m <m@example.org>", "HOMEPAGE": "https://example.org"}, []),
        # keyring-name defaults to repo-name: warned once, for repo-name
        ({"REPO_NAME": "r$X"}, ["repo-name"]),
        ({"REPO_NAME": "r", "KEYRING_NAME": "k$X"}, ["keyring-name"]),
        ({"REPO_NAME": "r", "MAINTAINER": "$", "HOMEPAGE": "${X}"}, ["maintainer", "homepage"]),
    ],
)
def test_dollar_inputs(environ: dict[str, str], expected: list[str]) -> None:
    environ = {"MAINTAINER": "m", "HOMEPAGE": "h"} | environ
    assert keyring.dollar_inputs(config.load(environ)) == expected


def test_nfpm_config_is_plain_strings() -> None:
    hostile = "x # comment\nscripts:\n  postinstall: /tmp/evil\n'\"{[&*!|>%@`"
    cfg = config.load({"REPO_NAME": "r", "MAINTAINER": hostile, "HOMEPAGE": hostile})
    parsed = yaml.safe_load(keyring.nfpm_config(cfg, keyring.Decision(1, "2021-01-01.000000", T2021), []))
    assert "scripts" not in parsed
    assert parsed["maintainer"] == parsed["homepage"] == hostile


def test_nfpm_env_is_minimal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMPORT_FROM_REPO", "deb https://u:pw@h/ x main")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "t")
    assert set(keyring.nfpm_env()) <= {"PATH", "HOME", "TMPDIR"}


def test_same_tree(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "k.gpg").write_bytes(b"key")
    assert keyring.same_tree(a, b)
    (b / "sub" / "k.gpg").write_bytes(b"other")
    assert not keyring.same_tree(a, b)
    # a symlink to the same content is no regular file
    (b / "sub" / "k.gpg").unlink()
    (b / "sub" / "k.gpg").symlink_to(a / "sub" / "k.gpg")
    assert not keyring.same_tree(a, b)
    assert not keyring.same_tree(b, a)
    assert not keyring.same_tree(a, tmp_path / "missing")
