"""Reading package files (.deb control fields, .dsc, checksums), deb822 parsing and Debian version comparison."""

from __future__ import annotations

import codecs
import hashlib
import os
import re
from pathlib import Path
from typing import cast

from debian import deb822
from debian.debian_support import Version

from . import proc

# deb822 decodes with this codec: UTF-8, other bytes (e.g. a Latin-1 Maintainer) are kept as surrogates like in
# proc. deb822 needs bytes for that, it encodes str input strictly.
ENCODING = "apt_repo_action_surrogateescape"


def _codec(name: str) -> codecs.CodecInfo | None:
    if name != ENCODING:
        return None
    return codecs.CodecInfo(
        lambda text, errors="strict": codecs.utf_8_encode(text, proc.ERRORS),
        lambda data, errors="strict": codecs.utf_8_decode(data, proc.ERRORS, True),
        name=ENCODING,
    )


codecs.register(_codec)


def parse[T: deb822.Deb822](data: bytes, cls: type[T] = deb822.Deb822) -> T:
    """The first paragraph of deb822 data (a clearsigned one without its PGP armor)."""
    return cls(data, encoding=ENCODING)


# a line of only spaces/tabs: python-debian would continue the paragraph, APT ends it
_BLANK_LINE_RE = re.compile(rb"^[ \t]+(?=\r?$)", re.MULTILINE)


def paragraphs[T: deb822.Deb822](data: bytes, cls: type[T] = deb822.Deb822) -> list[T]:
    """All paragraphs of deb822 data, e.g. a Packages (cls deb822.Packages) or Sources index. Like APT, a line of
    only whitespace separates paragraphs."""
    data = _BLANK_LINE_RE.sub(b"", data)
    return list(cls.iter_paragraphs(data, use_apt_pkg=False, encoding=ENCODING))


def find_packages(directory: Path | str | None) -> list[Path]:
    """.deb/.dsc files below a dir (none for an empty or missing dir), sorted by path bytes.

    Regular files only (no symlinks), symlinked dirs are not followed.
    """
    if not directory or not os.path.isdir(directory):
        return []
    found: list[str] = []
    for root, _dirs, files in os.walk(directory):
        for name in files:
            path = os.path.join(root, name)
            if name.endswith((".deb", ".dsc")) and not os.path.islink(path) and os.path.isfile(path):
                found.append(path)
    found.sort(key=os.fsencode)
    return [Path(p) for p in found]


_control_cache: dict[tuple[str, int, int], deb822.Deb822] = {}


def _cached(deb: Path | str, check: bool) -> deb822.Deb822 | None:
    st = os.stat(deb)
    key = (os.fspath(deb), st.st_mtime_ns, st.st_size)
    if key not in _control_cache:
        result = proc.run(["dpkg-deb", "-f", deb], check=check, capture=True, text=False)
        if result.returncode != 0:
            return None
        _control_cache[key] = parse(result.stdout)
    return _control_cache[key]


def control(deb: Path | str) -> deb822.Deb822:
    """All control fields of a .deb (``dpkg-deb -f``, case-insensitive names). Cached per file state.

    A failing dpkg-deb fails the run (its error is shown).
    """
    # check=True: a failure does not return
    return cast(deb822.Deb822, _cached(deb, check=True))


def control_or_none(deb: Path | str) -> deb822.Deb822 | None:
    """Like :func:`control`, but None if dpkg-deb fails (its error is not shown)."""
    return _cached(deb, check=False)


def get(fields: deb822.Deb822, name: str) -> str:
    """A control field by case-insensitive name, empty if missing."""
    return fields.get(name) or ""


def field(deb: Path | str, name: str) -> str:
    """A control field of a .deb, case-insensitive name, empty if missing."""
    return get(control(deb), name)


def dsc_version(dsc: Path | str) -> str:
    """Version of a .dsc, empty if missing."""
    return get(parse(Path(dsc).read_bytes(), deb822.Dsc), "Version")


def version_gt(a: str, b: str) -> bool:
    """``dpkg --compare-versions a gt b``, false for an invalid version."""
    try:
        return Version(a) > Version(b)
    except ValueError:
        return False


def sha256(path: Path | str) -> str:
    """SHA256 hex digest of a file, empty if it cannot be read."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()
