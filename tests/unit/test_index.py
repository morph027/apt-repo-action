"""Release parsing and verified index fetching (shared by published-url and the import)."""

from __future__ import annotations

import bz2
import functools
import gzip
import hashlib
import http.server
import lzma
from collections.abc import Callable
from pathlib import Path

import pytest
from debian import deb822

from apt_repo_action import debs, index

RELEASE = b"""\
Codename: testrepo
MD5Sum:
 0123 10 main/binary-amd64/Packages
SHA256:
 aaaa 10 main/binary-amd64/Packages
 bbbb x main/binary-amd64/Packages.gz
 short main/binary-amd64/Packages.xz
Other: x
 cccc 10 main/binary-arm64/Packages
"""


def test_listed_only_from_the_sha256_section() -> None:
    release = index.parse_release(RELEASE)
    assert index.listed(release, "main/binary-amd64/Packages") == ("aaaa", 10)
    assert index.listed(release, "main/binary-amd64/Packages.gz") == ("bbbb", None)
    assert index.listed(release, "main/binary-amd64/Packages.xz") is None
    assert index.listed(release, "main/binary-arm64/Packages") is None
    assert index.listed(index.parse_release(b""), "x") is None


def test_inrelease_armor_is_stripped() -> None:
    signed = (
        b"-----BEGIN PGP SIGNED MESSAGE-----\r\nHash: SHA512\r\n \r\nCodename: d\r\nSHA256:\r\n"
        b" aaaa 5 main/binary-amd64/Packages\r\n-----BEGIN PGP SIGNATURE-----\r\nxyz\r\n-----END PGP SIGNATURE-----\r\n"
    )
    release = index.parse_release(signed)
    assert release["Codename"] == "d"
    assert "Hash" not in release
    assert index.listed(release, "main/binary-amd64/Packages") == ("aaaa", 5)


def test_dsc_version(tmp_path: Path) -> None:
    dsc = tmp_path / "x.dsc"
    dsc.write_bytes(b"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\nSource: x\nVersion:\t1:2.0-1  \n")
    assert debs.dsc_version(dsc) == "1:2.0-1"


# --- index path guard ---


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/pool/main/h/hello_1.0_amd64.deb",
        "pool/../hello_1.0_amd64.deb",
        "pool//hello_1.0_amd64.deb",
        "pool\\hello_1.0_amd64.deb",
        "pool/hello\n_1.0_amd64.deb",
        "pool/main/h/.hidden.deb",
    ],
)
def test_guard_rejects(path: str) -> None:
    assert index.invalid_index_path(path)


@pytest.mark.parametrize(
    ("path", "suffixes"),
    [
        ("pool/main/h/hello/hello_1%3a1.0+b1~rc1_amd64.deb", index.BINARY_SUFFIXES),
        ("pool/main/h/hello/hello_1.0.orig.tar.gz.asc", index.SOURCE_SUFFIXES),
    ],
)
def test_guard_accepts(path: str, suffixes: tuple[str, ...]) -> None:
    assert index.invalid_index_path(path, suffixes) == ""


def test_path_inside_rejects_symlink_escape_and_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "pool").mkdir(parents=True)
    (root / "pool" / "out").symlink_to(tmp_path)
    assert index.path_inside(root, "pool/a.deb") == root / "pool" / "a.deb"
    with pytest.raises(ValueError, match="outside"):
        index.path_inside(root, "pool/out/a.deb")
    with pytest.raises(ValueError, match="outside"):
        index.path_inside(root, "")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def site(tmp_path: Path, serve: Callable[..., http.server.ThreadingHTTPServer]) -> tuple[Path, str]:
    root = tmp_path / "site"
    root.mkdir()
    httpd = serve(functools.partial(_Quiet, directory=str(root)))
    return root, f"http://127.0.0.1:{httpd.server_address[1]}/"


def test_fetch_index_falls_back_with_reasons(site: tuple[Path, str], tmp_path: Path) -> None:
    root, url = site
    sources = b"Package: hello\nVersion: 1.0\nChecksums-Sha256:\n aaaa 10 hello_1.0.dsc\n"
    files = {
        # listed, but tampered
        "Sources.xz": (lzma.compress(b"tampered"), lzma.compress(sources)),
        # listed, missing
        "Sources.gz": None,
        "Sources.bz2": (bz2.compress(sources), bz2.compress(sources)),
    }
    lines = []
    (root / "main/source").mkdir(parents=True)
    for name, data in files.items():
        if data is None:
            lines.append(f" {'0' * 64} 1 main/source/{name}\n")
            continue
        (root / "main/source" / name).write_bytes(data[0])
        lines.append(f" {hashlib.sha256(data[1]).hexdigest()} {len(data[0])} main/source/{name}\n")
    release = index.parse_release(("SHA256:\n" + "".join(lines)).encode())
    result = index.fetch_index(url, release, "main/source/Sources", tmp_path)
    assert result.url == f"{url}main/source/Sources.bz2"
    assert result.failures == (
        f"{url}main/source/Sources.xz (does not match the SHA256 of the Release)",
        f"{url}main/source/Sources.gz (HTTP 404)",
    )
    [paragraph] = result.paragraphs
    assert paragraph["Checksums-Sha256"] == [{"sha256": "aaaa", "size": "10", "name": "hello_1.0.dsc"}]
    # no temporary index file is left
    assert not list(tmp_path.glob("index.*"))
    # nothing listed
    assert index.fetch_index(url, release, "main/binary-amd64/Packages", tmp_path) == index.Index()


def test_download_verifies(site: tuple[Path, str], tmp_path: Path) -> None:
    root, url = site
    (root / "a.deb").write_bytes(b"content")
    sha = hashlib.sha256(b"content").hexdigest()
    dest = tmp_path / "a.deb"
    assert index.download(f"{url}a.deb", dest, sha, 7) == ""
    assert dest.read_bytes() == b"content"
    assert index.download(f"{url}a.deb", dest, sha, 100) == "does not match the Size of its index (7 != 100)"
    assert not dest.exists()
    assert index.download(f"{url}a.deb", dest, sha, 3) == "does not match the Size of its index (larger than 3 bytes)"
    assert not dest.exists()
    # digests are compared case-insensitively
    assert index.download(f"{url}a.deb", dest, sha.upper(), 7) == ""
    assert index.download(f"{url}a.deb", dest, "0" * 64, cache_bust=True) == "does not match the SHA256 of its index"
    assert not dest.exists()


def test_corrupt_index_matching_the_release_is_a_failure(site: tuple[Path, str], tmp_path: Path) -> None:
    # truncated, but listed with its own SHA256: never decompressed to a partial (here empty) index
    root, url = site
    packages = b"".join(b"Package: p%d\nVersion: 1\n\n" % i for i in range(2000))
    files = {"Packages.xz": lzma.compress(packages)[:-100], "Packages.gz": gzip.compress(packages)[:-100]}
    (root / "main/binary-amd64").mkdir(parents=True)
    lines = []
    for name, data in files.items():
        (root / "main/binary-amd64" / name).write_bytes(data)
        lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data)} main/binary-amd64/{name}\n")
    release = index.parse_release(("SHA256:\n" + "".join(lines)).encode())
    result = index.fetch_index(url, release, "main/binary-amd64/Packages", tmp_path)
    assert result.url == "" and result.paragraphs == []
    assert [f.split(" (")[0] for f in result.failures] == [f"{url}main/binary-amd64/{n}" for n in files]
    assert all("corrupt" in f for f in result.failures)
    # the next compression is used
    (root / "main/binary-amd64/Packages.bz2").write_bytes(data := bz2.compress(packages))
    lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data)} main/binary-amd64/Packages.bz2\n")
    release = index.parse_release(("SHA256:\n" + "".join(lines)).encode())
    result = index.fetch_index(url, release, "main/binary-amd64/Packages", tmp_path)
    assert result.url.endswith("Packages.bz2") and len(result.paragraphs) == 2000


@pytest.mark.parametrize("suffix", [".xz", ".gz", ".bz2"])
def test_decompress_rejects_garbage(tmp_path: Path, suffix: str) -> None:
    (tmp_path / "x").write_bytes(b"no compressed data")
    with pytest.raises(index.Corrupt):
        index.decompress(tmp_path / "x", suffix)


def test_whitespace_only_line_separates_paragraphs() -> None:
    data = b"Package: a\nVersion: 1\n \t\nPackage: b\nDescription: x\n .\n more\r\n \r\nPackage: c\n"
    parsed = debs.paragraphs(data, deb822.Packages)
    assert [p["Package"] for p in parsed] == ["a", "b", "c"]
    assert parsed[1]["Description"] == "x\n .\n more"
