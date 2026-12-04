"""Verified APT indexes and pool downloads, shared by the published index (published.py) and the import (mirror.py).

API:

- ``parse_release(data: bytes) -> deb822.Release``: a Release or InRelease (the PGP armor is stripped; the
  signature is not checked here).
- ``listed(release, path) -> tuple[str, int | None] | None``: (SHA256 in lower case, Size) of a file in the SHA256
  section of a Release, None if not listed (the Size is None if it is no number).
- ``fetch_index(dist_url: str, release: deb822.Release, path: str, workdir: Path) -> Index``: the index
  ``<dist_url><path>`` (``path`` like ``main/binary-amd64/Packages`` or ``main/source/Sources``, dist_url ending
  with "/") in the first compression of INDEX_SUFFIXES the Release lists that can be fetched (size limit from the
  Release), matches the SHA256 and decompresses completely within MAX_INDEX_BYTES. ``Index.paragraphs`` are
  deb822.Packages/deb822.Sources paragraphs; ``Index.url`` is empty if none worked, ``Index.failures`` says why
  per listed compression. A temporary file in workdir is removed again.
- ``download(url: str, dest: Path, sha256: str, size: int | None = None, *, cache_bust: bool = False) -> str``:
  download into the file dest, verified against the SHA256 (and Size) of its index; empty on success, else why
  not (dest is removed then), SHA256_MISMATCH or SIZE_MISMATCH (with details) if the content does not match.
- ``invalid_index_path(path, suffixes=BINARY_SUFFIXES) -> str`` / ``path_inside(root, relative) -> Path``: the
  guard for file paths taken from an index.

Messages (``Index.failures``, the result of ``download``) contain no passwords.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import re
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from debian import deb822

from . import debs, http

# index compressions, smallest download first
INDEX_SUFFIXES = (".xz", ".gz", ".bz2", "")
# size limits: Release/InRelease/Release.gpg, an index without Size in the Release, a decompressed index
MAX_RELEASE_BYTES = 32 << 20
MAX_INDEX_BYTES = 1 << 30

# results of download() for a file that does not match its index (the Size one is followed by details)
SHA256_MISMATCH = "does not match the SHA256 of its index"
SIZE_MISMATCH = "does not match the Size of its index"
# file names an index may point to (the basename of a Packages Filename or a Sources file)
BINARY_SUFFIXES = (".deb", ".udeb", ".ddeb")
SOURCE_SUFFIXES = (
    ".dsc",
    ".tar",
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.lzma",
    ".tar.zst",
    ".diff.gz",
    ".asc",
)
# a package file name: no hidden files, no option-like names, only the characters of Debian package names, versions
# and architectures (":" and "%" for epochs, kept or URL-encoded by some archive tools)
_POOL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+~_:%-]*")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def invalid_index_path(path: str, suffixes: tuple[str, ...] = BINARY_SUFFIXES) -> str:
    """Why a file path taken from an index (e.g. a Packages ``Filename``) must not be used, empty if it is safe.

    Safe: a relative path of non-empty components without ``.``/``..``, backslashes or control characters, whose
    basename is a package file name ending with one of ``suffixes``. Such a path stays below the dir it is joined to
    (unless that tree contains symlinks, see :func:`path_inside`).
    """
    if not path:
        return "empty file name"
    if _CONTROL_RE.search(path):
        return "control character in file name"
    if "\\" in path:
        return "backslash in file name"
    if path.startswith("/"):
        return "absolute file name"
    parts = path.split("/")
    if any(p == "" for p in parts):
        return "empty path component"
    if any(p in (".", "..") for p in parts):
        return "relative path component (. or ..)"
    name = parts[-1]
    if not _POOL_NAME_RE.fullmatch(name) or not any(name.endswith(s) and len(name) > len(s) for s in suffixes):
        return f"{name} is no package file name ({'/'.join(suffixes)})"
    return ""


def path_inside(root: Path, relative: str) -> Path:
    """root/relative, ValueError if it resolves (following symlinks) to a path outside of root or to root itself."""
    target = root / relative
    resolved_root = root.resolve()
    resolved = target.resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        raise ValueError(f"{target} is outside of {root}")
    return target


def parse_release(data: bytes) -> deb822.Release:
    return debs.parse(data, deb822.Release)


def listed(release: deb822.Release, path: str) -> tuple[str, int | None] | None:
    for entry in release.get("SHA256") or []:
        if entry.get("name") == path:
            size = entry.get("size", "")
            return entry.get("sha256", "").lower(), int(size) if size.isascii() and size.isdigit() else None
    return None


_OPENERS = {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open}


class Corrupt(ValueError):
    """Compressed data that cannot be decompressed (truncated, corrupt, trailing garbage)."""


def decompress(path: Path, suffix: str, limit: int = MAX_INDEX_BYTES) -> bytes:
    """A file decompressed by its suffix (concatenated streams too, suffix "": as it is), http.TooLarge once the
    output exceeds limit bytes, Corrupt if the data cannot be decompressed completely (never a partial result)."""
    out = bytearray()
    opener = _OPENERS.get(suffix)
    with open(path, "rb") if opener is None else opener(path, "rb") as fh:
        while True:
            try:
                chunk = fh.read(1 << 20)
            # gzip: EOFError (truncated), BadGzipFile (an OSError), zlib.error; bz2: OSError, EOFError; xz: LZMAError,
            # EOFError
            except (EOFError, OSError, zlib.error, lzma.LZMAError) as exc:
                if opener is None:
                    raise
                raise Corrupt(f"corrupt {suffix} data: {exc or type(exc).__name__}") from exc
            if not chunk:
                break
            out += chunk
            if len(out) > limit:
                raise http.TooLarge(f"Index larger than {limit} bytes when decompressed")
    return bytes(out)


@dataclass(frozen=True)
class Index:
    # the fetched URL (with compression suffix), empty if no listed compression worked
    url: str = ""
    paragraphs: list[deb822.Deb822] = field(default_factory=list)
    # "<url> (<reason>)" of every listed compression that failed
    failures: tuple[str, ...] = ()


def _fetch_verified(url: str, dest: Path, sha256: str, size: int | None) -> str:
    problem = http.fetch(http.cache_busting(url), dest, MAX_INDEX_BYTES if size is None else size).error
    if not problem and debs.sha256(dest) != sha256:
        problem = "does not match the SHA256 of the Release"
    return problem


def fetch_index(dist_url: str, release: deb822.Release, path: str, workdir: Path) -> Index:
    cls = deb822.Sources if path.rsplit("/", 1)[-1] == "Sources" else deb822.Packages
    failures = []
    for suffix in INDEX_SUFFIXES:
        entry = listed(release, f"{path}{suffix}")
        if entry is None:
            continue
        url = f"{dist_url}{path}{suffix}"
        fd, name = tempfile.mkstemp(prefix="index.", suffix=suffix, dir=workdir)
        os.close(fd)
        dest = Path(name)
        try:
            problem = _fetch_verified(url, dest, *entry)
            if not problem:
                try:
                    return Index(url, debs.paragraphs(decompress(dest, suffix), cls), tuple(failures))
                except http.TooLarge as exc:
                    problem = exc.strerror or ""
                except Corrupt as exc:
                    problem = str(exc)
        finally:
            dest.unlink(missing_ok=True)
        failures.append(http.redact(f"{url} ({problem})"))
    return Index(failures=tuple(failures))


def download(url: str, dest: Path, sha256: str, size: int | None = None, *, cache_bust: bool = False) -> str:
    problem = http.fetch(http.cache_busting(url) if cache_bust else url, dest, size).error
    if problem.startswith(http.TOO_LARGE):
        problem = f"{SIZE_MISMATCH} (larger than {size} bytes)"
    elif not problem and size is not None and (actual := dest.stat().st_size) != size:
        problem = f"{SIZE_MISMATCH} ({actual} != {size})"
    if not problem and debs.sha256(dest) != sha256.lower():
        problem = SHA256_MISMATCH
    if problem:
        dest.unlink(missing_ok=True)
    return problem
