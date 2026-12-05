"""published-url: URL derivation, index entries and warnings the integration tests do not reach."""

from __future__ import annotations

import functools
import hashlib
import http.server
from collections.abc import Callable
from pathlib import Path

import pytest
from debian import deb822

from apt_repo_action import config, debs, gha, published
from apt_repo_action import http as fetching


@pytest.mark.parametrize(
    ("url", "import_from", "expected"),
    [
        ("", "", ""),
        ("https://example.invalid/repo", "", "https://example.invalid/repo/"),
        ("https://example.invalid/repo/", "http://other.invalid/", "https://example.invalid/repo/"),
        ("", "deb https://a.invalid/\tnoble main", "https://a.invalid/"),
        ("", "deb ftp://a.invalid/ noble main", ""),
    ],
)
def test_derive_url(url: str, import_from: str, expected: str) -> None:
    assert published.derive_url(url, import_from) == expected


def test_entries(capsys: pytest.CaptureFixture[str]) -> None:
    text = (
        b"Package: hello\nVersion: 1.0\nArchitecture: amd64\nSHA256: AB\nSize: 7\n"
        b"Filename: pool/main/h/hello/hello_1.0_amd64.deb\n"
        b"\nPackage: nosize\nVersion: 1.0\nArchitecture: all\nSHA256: s\nFilename: pool/n.deb\n"
        b"\nPackage: evil\nVersion: 1.0\nArchitecture: amd64\nSHA256: s\nFilename: ../../x.deb\n"
        b"\nPackage: badsize\nVersion: 1.0\nArchitecture: amd64\nSHA256: s\nSize: -1\nFilename: pool/b.deb\n"
        b"\nPackage: nosha\nVersion: 1.0\nArchitecture: amd64\nFilename: pool/n.deb\n"
        b"\nArchitecture: all\nSize: 1\n"
    )
    paragraphs = debs.paragraphs(text, deb822.Packages)
    assert published.entries(paragraphs, "https://r.invalid/") == [
        ("hello", "1.0", "amd64", "ab", "pool/main/h/hello/hello_1.0_amd64.deb", 7),
        ("nosize", "1.0", "all", "s", "pool/n.deb", None),
    ]
    out = capsys.readouterr().out
    assert "::warning title=Invalid index entry::evil 1.0 (amd64) in the index of https://r.invalid/ is ignored" in out
    assert "badsize 1.0 (amd64) in the index of https://r.invalid/ is ignored, its Size '-1' is no number." in out
    assert (
        "::warning title=Invalid index entry::nosha 1.0 (amd64) in the index of https://r.invalid/ is ignored, it has "
        "no SHA256." in out
    )
    assert "? ? (all) in the index of https://r.invalid/ is ignored, it has no Package, Version, SHA256, Filename." in (
        out
    )


def test_load_warns_about_a_release_without_sha256(
    tmp_path: Path, serve: Callable[..., http.server.ThreadingHTTPServer], capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "site"
    (root / "dists" / "d").mkdir(parents=True)
    (root / "dists" / "d" / "Release").write_text(
        "Codename: d\nComponents: main\nArchitectures: amd64\nMD5Sum:\n 0123456789abcdef0123456789abcdef 0 "
        "main/binary-amd64/Packages\n"
    )
    (root / "dists" / "d" / "main" / "binary-amd64").mkdir(parents=True)
    (root / "dists" / "d" / "main" / "binary-amd64" / "Packages").write_bytes(b"")
    httpd = serve(functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root)))
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    work = tmp_path / "work"
    work.mkdir()
    p = published.Published(config.load({"REPO_NAME": "r", "PUBLISHED_URL": url}), config.Paths(work, work))
    p.load("d", [])
    assert p.all_entries == []
    out = capsys.readouterr().out
    assert (
        f"::warning title=Published repository unavailable::{url}dists/d/Release has no SHA256 field (e.g. only "
        "MD5Sum or SHA1), its indexes cannot be verified, published packages are not checked." in out
    )
    # the index is not fetched
    assert "Packages" not in out


@pytest.mark.parametrize(
    ("size", "message"),
    [
        (100, "does not match the SHA256 of the published index (Size 7 != 100)."),
        (3, "does not match the SHA256 of the published index (Size larger than 3 bytes)."),
    ],
)
def test_download_checks_the_size(
    tmp_path: Path,
    serve: Callable[..., http.server.ThreadingHTTPServer],
    capsys: pytest.CaptureFixture[str],
    size: int,
    message: str,
) -> None:
    root = tmp_path / "site"
    (root / "pool").mkdir(parents=True)
    (root / "pool" / "a_1_all.deb").write_bytes(b"content")
    httpd = serve(functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root)))
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    p = published.Published(config.load({"REPO_NAME": "r", "PUBLISHED_URL": url}), config.Paths(tmp_path, tmp_path))
    entry = published.Entry("a", "1", "all", hashlib.sha256(b"content").hexdigest(), "pool/a_1_all.deb", size)
    with pytest.raises(gha.ActionFailed):
        p.download(entry, tmp_path / "dest")
    assert f"::error title=Published package unavailable::{url}pool/a_1_all.deb {message}" in capsys.readouterr().out
    assert not (tmp_path / "dest" / "a_1_all.deb").exists()
    assert p.download(entry._replace(size=7), tmp_path / "dest").read_bytes() == b"content"


def test_insecure_and_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # nothing listens on port 9 (discard) of localhost
    cfg = config.load({"REPO_NAME": "r", "PUBLISHED_URL": "HTTP://u:pw@127.0.0.1:9/"})
    p = published.Published(cfg, config.Paths(tmp_path, tmp_path / "repo"))
    monkeypatch.setattr(fetching, "_sleep", lambda _s: None)
    p.load("r", [])
    out = capsys.readouterr().out
    assert "::warning title=Insecure published-url::HTTP://u:***@127.0.0.1:9/ is not HTTPS" in out
    assert (
        "::warning title=Published repository unavailable::Could not fetch HTTP://u:***@127.0.0.1:9/dists/r/Release ("
        in out
    )
    assert "pw" not in out
