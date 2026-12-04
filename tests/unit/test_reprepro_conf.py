"""reprepro config handling: edge cases the bats suite (tests/repo.bats) does not reach."""

from __future__ import annotations

from pathlib import Path

import pytest

from apt_repo_action import reprepro_conf as rc


def conf(tmp_path: Path, text: str, name: str = "distributions") -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode())
    return path


def read(path: Path) -> str:
    return path.read_bytes().decode()


def test_add_architectures_missing_field_crlf(tmp_path: Path) -> None:
    path = conf(tmp_path, "Codename: testrepo\r\nComponents: main\r\n\r\nCodename: other\r\n")
    assert rc.add_architectures(path, "testrepo", ["arm64"]) == ["arm64"]
    assert read(path) == "Codename: testrepo\nComponents: main\nArchitectures: arm64\n\nCodename: other\n"


# bug: case-sensitive match on the first line of every stanza (not appended, or duplicated -> reprepro rejects it)
@pytest.mark.parametrize(
    ("text", "result"),
    [
        ("Codename: x\ncomponents:other\n", "Codename: x\ncomponents:other main\n"),
        ("Codename: x\nComponents: other # main\n", "Codename: x\nComponents: other main # main\n"),
        # present on a continuation line
        ("Codename: x\nComponents: other\n main\n", None),
        # only in the stanza of another codename
        (
            "Codename: x\nComponents: other\n#c\n\nCodename: y\nComponents: main\n",
            "Codename: x\nComponents: other main\n#c\n\nCodename: y\nComponents: main\n",
        ),
        (
            "Codename: y\nComponents: main\n\nCodename: x\nComponents: a.b\n",
            "Codename: y\nComponents: main\n\nCodename: x\nComponents: a.b main\n",
        ),
    ],
)
def test_append_component_in_stanza_of_codename(tmp_path: Path, text: str, result: str | None) -> None:
    path = conf(tmp_path, text)
    assert rc.append_component(path, "x", "main") is (result is not None)
    assert read(path) == (result or text)


def test_set_signwith_every_stanza(tmp_path: Path) -> None:
    path = conf(tmp_path, "Codename: one\n\nCodename: two\nSIGNWITH: x\n#c\n y\nLimit: 0\n")
    assert rc.set_signwith(path, "K") == (["x", "y"], True)
    assert read(path) == "Codename: one\nSignWith: K\n\nCodename: two\nSignWith: K\n#c\nLimit: 0\n"
    assert rc.set_signwith(path, "") == (["K"], True)
    assert rc.set_signwith(path, "") == ([], False)


def test_override_file_first_conf_and_stanza_wins(tmp_path: Path) -> None:
    a = conf(tmp_path, "Codename: x\nDebOverride: a \n\nCodename: x\nDebOverride: c\n", "a.conf")
    b = conf(tmp_path, "Codename: x\nDebOverride: b\n", "b.conf")
    kw = {"basedir": Path("/b"), "conf_dir": Path("/c"), "home": "/h", "cwd": "/w"}
    assert rc.override_file([a, b], "DebOverride", "x", **kw) == "/c/a"


def test_override_has_field_pattern_all_its_entries(tmp_path: Path) -> None:
    path = str(conf(tmp_path, "b* Priority important\nx? Section a\nb* Section games"))
    # the last line has no newline, it is still read
    assert rc.override_has_field(path, "bare", "Section")
    assert rc.override_has_field(path, "xy", "Section")
    assert not rc.override_has_field(path, "xyz", "Section")


# override file patterns (reprepro uses fnmatch)
@pytest.mark.parametrize(
    ("value", "pattern", "expected"),
    [
        ("bare", "[!b]are", False),
        ("bare", "[^b]are", False),
        ("care", "[^b]are", True),
        ("b[re", "b[re", True),
        ("Bare", "b*", False),
    ],
)
def test_override_pattern_match(value: str, pattern: str, expected: bool) -> None:
    assert rc._fnmatch(value, pattern) is expected
