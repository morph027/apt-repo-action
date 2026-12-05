"""Import downloader: mirror.list parsing, the index path guard, verification of downloads and filtering (Python
regex on the pool path) before downloading (the integration tests cover the import of a real repository)."""

from __future__ import annotations

import base64
import functools
import gzip
import hashlib
import http.server
import lzma
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from debian import deb822

from apt_repo_action import debs, gha, index, mirror

# --- mirror.list ---


def _arch() -> str:
    return "riscv64"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("deb-amd64 http://h.invalid/ d main", ("deb", ("amd64",), "http://h.invalid/", "d", ("main",))),
        (
            "  deb\thttp://h.invalid/x d main contrib ",
            ("deb", ("riscv64",), "http://h.invalid/x", "d", ("main", "contrib")),
        ),
        (
            "deb [arch=arm64,armhf signed-by=/k.gpg] https://h.invalid/ d main",
            ("deb", ("arm64", "armhf"), "https://h.invalid/", "d", ("main",)),
        ),
        ("deb-arm64 [trusted=yes] http://h.invalid/ d main", ("deb", ("arm64",), "http://h.invalid/", "d", ("main",))),
        ("deb-src http://h.invalid/ d main", ("deb-src", (), "http://h.invalid/", "d", ("main",))),
        ("deb-src-amd64 http://h.invalid/ d main", ("deb-src", (), "http://h.invalid/", "d", ("main",))),
        # flat repository: no components (rejected when importing)
        ("deb http://h.invalid/ ./", ("deb", ("riscv64",), "http://h.invalid/", "./", ())),
    ],
)
def test_parse_deb_lines(line: str, expected: tuple) -> None:
    [source] = mirror.parse_mirror_list(line, _arch)
    assert (source.kind, source.archs, source.uri, source.distribution, source.components) == expected


def test_parse_ignores_comments_and_warns_about_other_lines(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[str] = []

    def arch() -> str:
        calls.append("dpkg")
        return "amd64"

    text = "\n".join(
        [
            "# comment",
            "",
            "   ",
            "set base_path /elsewhere",
            "clean http://h.invalid/",
            "deb-i386 http://h.invalid/ a main",
            "deb [arch=arm64] http://h.invalid/ b main",
            "deb-amd64 http://h.invalid/",
            "rpm http://h.invalid/ c main",
            "deb http://h.invalid/ d main",
            "deb http://h.invalid/ e main",
        ]
    )
    sources = mirror.parse_mirror_list(text, arch)
    assert [(s.distribution, s.archs) for s in sources] == [
        ("a", ("i386",)),
        ("b", ("arm64",)),
        ("d", ("amd64",)),
        ("e", ("amd64",)),
    ]
    # the default architecture is looked up once, only when needed
    assert calls == ["dpkg"]
    out = capsys.readouterr().out
    for number in (4, 5, 8, 9):
        assert f"::warning title=Unsupported import-from-repo-url line::Line {number} is ignored" in out


def test_default_arch_without_dpkg_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(gha.ActionFailed):
        mirror.parse_mirror_list("deb http://h.invalid/ d main")
    assert "::error title=Unknown architecture::dpkg --print-architecture failed (dpkg not found)" in (
        capsys.readouterr().out
    )


def test_sources_index() -> None:
    sha = "a" * 64
    text = (
        f"Package: hello\nVersion: 1.0\nDirectory: pool/main/h/hello\nChecksums-Sha256:\n {sha} 10 hello_1.0.dsc\n"
        f" {sha} 20 hello_1.0.tar.xz\n {sha} 1 ../../escape.dsc\n\n"
        "Package: nosha\nVersion: 1\nDirectory: pool/main/n/nosha\n"
    )
    paragraphs = debs.paragraphs(text.encode(), deb822.Sources)
    files = mirror.index_files(paragraphs, "deb-src", "http://h.invalid:8080/debian", "Sources")
    assert [(f.url, f.size, f.filename) for f in files] == [
        ("http://h.invalid:8080/debian/pool/main/h/hello/hello_1.0.dsc", 10, "pool/main/h/hello/hello_1.0.dsc"),
        ("http://h.invalid:8080/debian/pool/main/h/hello/hello_1.0.tar.xz", 20, "pool/main/h/hello/hello_1.0.tar.xz"),
    ]


def test_packages_index_without_filename(capsys: pytest.CaptureFixture[str]) -> None:
    sha = "a" * 64
    text = (
        f"Package: hello\nVersion: 1.0\nFilename: pool/hello_1.0_all.deb\nSHA256: {sha}\n\n"
        f"Package: nofile\nVersion: 2\nSHA256: {sha}\n\nPackage: empty\nVersion: 3\nFilename:\nSHA256: {sha}\n"
    )
    paragraphs = debs.paragraphs(text.encode(), deb822.Packages)
    files = mirror.index_files(paragraphs, "deb", "http://h.invalid/", "Packages")
    assert [f.filename for f in files] == ["pool/hello_1.0_all.deb"]
    out = capsys.readouterr().out
    assert "::warning title=Invalid index entry::nofile 2 in Packages is ignored: no Filename.\n" in out
    assert "::warning title=Invalid index entry::empty 3 '' in Packages is ignored: empty file name.\n" in out


# --- downloads (local HTTP server) ---


@dataclass
class Site:
    root: Path
    url: str
    port: int
    # requested paths
    hits: list[str] = field(default_factory=list)
    # (host, path, Authorization header) of every request
    requests: list[tuple[str, str, str | None]] = field(default_factory=list)
    # Authorization required for requests to 127.0.0.1 (None: no auth)
    required: str | None = None


class _Handler(http.server.SimpleHTTPRequestHandler):
    site: Site

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        auth = self.headers.get("Authorization")
        self.site.hits.append(path)
        self.site.requests.append((host, path, auth))
        if self.site.required and host == "127.0.0.1" and auth != self.site.required:
            self.send_error(401)
        elif path.startswith("/redirect/"):
            # to another host (same server)
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.site.port}/{path.removeprefix('/redirect/')}")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            super().do_GET()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def site(tmp_path: Path, serve: Callable[..., http.server.ThreadingHTTPServer]) -> Site:
    root = tmp_path / "site"
    root.mkdir()
    state = Site(root, "", 0)
    handler = type("Handler", (_Handler,), {"site": state})
    httpd = serve(functools.partial(handler, directory=str(root)))
    state.port = httpd.server_address[1]
    state.url = f"http://127.0.0.1:{state.port}/"
    return state


def _deb(root: Path, filename: str, data: bytes, store: bool = True) -> str:
    """The Packages paragraph of a pool file (stored below root unless store is False)."""
    if store:
        (root / filename).parent.mkdir(parents=True, exist_ok=True)
        (root / filename).write_bytes(data)
    name = filename.rsplit("/", 1)[-1].split("_")[0]
    return (
        f"Package: {name}\nVersion: 1.0\nFilename: {filename}\nSize: {len(data)}\n"
        f"SHA256: {hashlib.sha256(data).hexdigest()}\n\n"
    )


def _repo(root: Path, indexes: dict[str, bytes], listed: dict[str, bytes] | None = None) -> str:
    """Store indexes below dists/d and its Release listing them (with the SHA256 of listed, default indexes)."""
    lines = []
    for path, data in indexes.items():
        (root / "dists" / "d" / path).parent.mkdir(parents=True, exist_ok=True)
        (root / "dists" / "d" / path).write_bytes(data)
        sha = hashlib.sha256((listed or indexes)[path]).hexdigest()
        lines.append(f" {sha} {len(data)} {path}\n")
    release = "Codename: d\nSHA256:\n" + "".join(lines)
    (root / "dists" / "d" / "Release").write_text(release)
    return release


def _run_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repos: str, **env: str) -> Path:
    import_dir = tmp_path / "import"
    import_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setenv("IMPORT_FROM_REPO", repos)
    for key in ("GITHUB_OUTPUT", "IMPORT_FROM_REPO_REGEX", "IMPORT_FROM_REPO_FAILURE_ALLOW"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    mirror._import(import_dir, work_dir)
    return import_dir


def test_release_falls_back_to_inrelease(site: Site, tmp_path: Path) -> None:
    sha = "a" * 64
    signed = (
        "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\nCodename: d\nSHA256:\n"
        f" {sha} 5 main/binary-amd64/Packages\n-----BEGIN PGP SIGNATURE-----\nxyz\n-----END PGP SIGNATURE-----\n"
    )
    (site.root / "dists" / "d").mkdir(parents=True)
    (site.root / "dists" / "d" / "InRelease").write_text(signed)
    importer = mirror._Importer(tmp_path, allow_failure=False)
    release = importer.release(site.url, "d")
    assert release is not None and release["Codename"] == "d"
    assert index.listed(release, "main/binary-amd64/Packages") == (sha, 5)
    assert site.hits == ["/dists/d/Release", "/dists/d/InRelease"]
    assert importer.failures == 0
    # no temporary file is left
    assert [p.name for p in tmp_path.iterdir()] == ["site"]


def test_index_failure_is_reported(site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # the reasons per compression are covered by test_index.py
    path = "main/binary-amd64/Packages"
    release = index.parse_release(
        _repo(site.root, {f"{path}.xz": lzma.compress(b"tampered")}, {f"{path}.xz": lzma.compress(b"")}).encode()
    )
    importer = mirror._Importer(tmp_path, allow_failure=True)
    source = mirror.Source("deb", ("amd64",), site.url, "d", ("main",))
    assert importer.index(source, release, path) == []
    assert importer.index(source, release, "main/binary-arm64/Packages") == []
    assert importer.failures == 2
    dist = f"{site.url}dists/d/"
    assert capsys.readouterr().out == (
        f"::warning title=Import failed::Could not fetch {dist}{path}: {dist}{path}.xz (does not match the SHA256 "
        "of the Release).\n"
        f"::warning title=Import failed::{dist}main/binary-arm64/Packages is not listed in the Release of d.\n"
    )


_POOL = ("pool/main/h/hello/hello_1.0_amd64.deb", "pool/main/n/noarch/noarch_1.0_all.deb", "pool/main/d/d_1_all.udeb")


@pytest.mark.parametrize(
    ("regex", "kind", "expected"),
    [
        # default: .deb files only
        ("", "deb", ["hello_1.0_amd64.deb", "noarch_1.0_all.deb"]),
        # searched in the pool path, not anchored
        ("/hello_", "deb", ["hello_1.0_amd64.deb"]),
        (r"_(arm64|all)\.deb$", "deb", ["noarch_1.0_all.deb"]),
        ("^main/", "deb", []),
        # deb-src: the Sources Directory joined with the file
        (r"^pool/main/h/hello/.*\.dsc$", "deb-src", ["hello_1.0.dsc"]),
        ("", "deb-src", []),
    ],
)
def test_import_filters_before_downloading(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    regex: str,
    kind: str,
    expected: list[str],
) -> None:
    if kind == "deb":
        index = "".join(_deb(site.root, f, f.encode()) for f in _POOL)
        path = "main/binary-amd64/Packages.gz"
    else:
        files = {"hello_1.0.dsc": b"dsc", "hello_1.0.tar.xz": b"tar"}
        sums = "".join(f" {hashlib.sha256(d).hexdigest()} {len(d)} {n}\n" for n, d in files.items())
        index = f"Package: hello\nVersion: 1.0\nDirectory: pool/main/h/hello\nChecksums-Sha256:\n{sums}\n"
        for name, data in files.items():
            (site.root / "pool/main/h/hello").mkdir(parents=True, exist_ok=True)
            (site.root / "pool/main/h/hello" / name).write_bytes(data)
        path = "main/source/Sources.gz"
    _repo(site.root, {path: gzip.compress(index.encode())})
    env = {"IMPORT_FROM_REPO_REGEX": regex, "IMPORT_FROM_REPO_FAILURE_ALLOW": "true"}
    import_dir = _run_import(tmp_path, monkeypatch, f"{kind}-amd64 {site.url} d main", **env)
    assert sorted(p.name for p in import_dir.iterdir()) == expected
    # only the wanted files are downloaded
    assert sorted(h.rsplit("/", 1)[-1] for h in site.hits if h.startswith("/pool/")) == expected
    # no match is a failure (a warning with import-from-repo-failure-allow)
    assert ("::warning title=Import failed::None of the " in capsys.readouterr().out) == (not expected)


@pytest.mark.parametrize(("allow", "level"), [("", "error"), ("true", "warning")])
def test_import_without_matching_files_fails(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    allow: str,
    level: str,
) -> None:
    _repo(site.root, {"main/binary-amd64/Packages": "".join(_deb(site.root, f, f.encode()) for f in _POOL).encode()})
    repos = f"deb-amd64 {site.url} d main"
    env = {"IMPORT_FROM_REPO_REGEX": r"_arm64\.deb$", "IMPORT_FROM_REPO_FAILURE_ALLOW": allow}
    if level == "error":
        with pytest.raises(gha.ActionFailed):
            _run_import(tmp_path, monkeypatch, repos, **env)
    else:
        assert list(_run_import(tmp_path, monkeypatch, repos, **env).iterdir()) == []
    out = capsys.readouterr().out
    assert "0 of 3 listed files match import-from-repo-regex _arm64\\.deb$\n" in out
    assert (
        f"::{level} title=Import failed::None of the 3 files listed in the import-from-repo-url indexes match "
        "import-from-repo-regex _arm64\\.deb$ (searched in the pool path, like pool/main/h/hello/hello_1.0_amd64.deb), "
        "nothing to import.\n" in out
    )
    assert not any(h.startswith("/pool/") for h in site.hits)


@pytest.mark.parametrize(("allow", "level"), [("", "error"), ("true", "warning")])
def test_import_release_without_sha256_fails(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    allow: str,
    level: str,
) -> None:
    packages = _deb(site.root, "pool/a_1.0_all.deb", b"a").encode()
    (site.root / "dists/d/main/binary-amd64").mkdir(parents=True)
    (site.root / "dists/d/main/binary-amd64/Packages").write_bytes(packages)
    (site.root / "dists/d/Release").write_text(
        f"Codename: d\nMD5Sum:\n {hashlib.md5(packages).hexdigest()} {len(packages)} main/binary-amd64/Packages\n"  # noqa: S324
    )
    repos = f"deb-amd64 {site.url} d main\ndeb-arm64 {site.url} d main"
    if level == "error":
        with pytest.raises(gha.ActionFailed):
            _run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_FAILURE_ALLOW=allow)
    else:
        assert list(_run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_FAILURE_ALLOW=allow).iterdir()) == []
    out = capsys.readouterr().out
    message = (
        f"::{level} title=Import failed::The Release of {site.url} d has no SHA256 field (e.g. only MD5Sum or SHA1), "
        "its indexes cannot be verified: since v4 they are verified against the SHA256 of the Release only.\n"
    )
    # once per Release, not per index
    assert out.count(message) == 1
    assert "is not listed in the Release" not in out
    assert site.hits == ["/dists/d/Release"]


def test_import_invalid_regex(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # also with import-from-repo-failure-allow, before anything is fetched
    with pytest.raises(gha.ActionFailed):
        _run_import(
            tmp_path,
            monkeypatch,
            f"deb {site.url} d main",
            IMPORT_FROM_REPO_REGEX="(",
            IMPORT_FROM_REPO_FAILURE_ALLOW="true",
        )
    assert (
        "::error title=Invalid import-from-repo-regex::(: missing ), unterminated subpattern" in capsys.readouterr().out
    )
    assert site.hits == []


@pytest.mark.parametrize(("regex", "warned"), [(r"^.*_\(arm64\|all\)\.deb", True), (r"_(arm64|all)\.deb$", False)])
def test_import_warns_about_find_style_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], regex: str, warned: bool
) -> None:
    monkeypatch.setattr(mirror, "parse_mirror_list", lambda text: [])
    with pytest.raises(gha.ActionFailed):
        _run_import(tmp_path, monkeypatch, "deb http://h.invalid/ d main", IMPORT_FROM_REPO_REGEX=regex)
    out = capsys.readouterr().out
    assert ("::warning title=find-style import-from-repo-regex::" in out) is warned
    if warned:
        assert r"since v4 it is a Python regex searched in the pool path" in out and r"_(arm64|all)\.deb$" in out


@pytest.mark.parametrize(
    ("regex", "filename", "warned"),
    [
        # matching nothing: the failure comes with the warning
        (r"^/var/spool/apt-mirror/mirror/.*\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", True),
        (r".*/pool/main/.*\.deb", "pool/main/h/hello/hello_1.0_amd64.deb", True),
        (r"mirror\.example\.com/.*\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", True),
        (r"mirror.example.com/.*\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", True),
        # the host is case-insensitive
        (r"MIRROR\.Example\.COM/.*\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", True),
        # not apt-mirror-style: the failure only
        (r"_(arm64|all)\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", False),
        (r"^main/", "pool/main/h/hello/hello_1.0_amd64.deb", False),
        # matching: no warning, even with a dir before pool/ (Docker-style dists/<suite>/pool/... Filenames)
        (r"/pool/stable/.*\.deb$", "dists/bookworm/pool/stable/amd64/containerd.io_1.0_amd64.deb", False),
        (r".*/pool/main/.*\.deb", "dists/d/pool/main/h/hello/hello_1.0_amd64.deb", False),
        (r"^pool/main/", "pool/main/h/hello/hello_1.0_amd64.deb", False),
        (r"^.*/hello_.*\.deb", "pool/main/h/hello/hello_1.0_amd64.deb", False),
        (r"\.deb$", "pool/main/h/hello/hello_1.0_amd64.deb", False),
    ],
)
def test_import_warns_about_apt_mirror_style_regex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    regex: str,
    filename: str,
    warned: bool,
) -> None:
    sources = [mirror.Source("deb", ("amd64",), "https://u:p@mirror.example.com:8443/debian", "d", ("main",))]
    file = mirror.File(f"https://mirror.example.com:8443/debian/{filename}", "0" * 64, None, filename)
    monkeypatch.setattr(mirror, "parse_mirror_list", lambda text: sources)
    monkeypatch.setattr(mirror._Importer, "files", lambda self, sources: [file])
    monkeypatch.setattr(mirror._Importer, "download", lambda self, file: None)
    repos = "deb-amd64 https://mirror.example.com/ d main"
    matched = re.search(regex, filename) is not None
    if matched:
        _run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_REGEX=regex)
    else:
        with pytest.raises(gha.ActionFailed):
            _run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_REGEX=regex)
    out = capsys.readouterr().out
    assert ("::warning title=apt-mirror-style import-from-repo-regex::" in out) is warned
    # the warning only accompanies the failure
    assert ("::error title=Import failed::None of the " in out) is not matched
    if warned:
        assert f"{regex} looks like a path of the apt-mirror directory layout" in out


def test_main_uses_a_fresh_work_dir_and_removes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # replaces the former end-to-end test "uses a fresh apt-mirror base path for every run and removes it afterwards"
    work_dirs: list[Path] = []
    monkeypatch.setattr(mirror, "_import", lambda import_dir, work_dir: work_dirs.append(work_dir))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    mirror.main()
    mirror.main()
    assert len(set(work_dirs)) == 2
    assert all(d.parent == tmp_path and d.name.startswith("apt-repo-action-mirror.") for d in work_dirs)
    assert not any(d.exists() for d in work_dirs)


def test_import_same_basename(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    components = {"main": b"a", "contrib": b"a", "non-free": b"other"}
    _repo(
        site.root,
        {
            f"{c}/binary-amd64/Packages": _deb(site.root, f"pool/{c}/a_1.0_all.deb", data).encode()
            for c, data in components.items()
        },
    )
    with pytest.raises(gha.ActionFailed):
        _run_import(tmp_path, monkeypatch, f"deb-amd64 {site.url} d main contrib non-free")
    out = capsys.readouterr().out
    assert f"Skipping {site.url}pool/contrib/a_1.0_all.deb, identical to {site.url}pool/main/a_1.0_all.deb" in out
    assert (
        f"::error title=Import failed::{site.url}pool/non-free/a_1.0_all.deb differs from "
        f"{site.url}pool/main/a_1.0_all.deb, both would be imported as a_1.0_all.deb." in out
    )
    # nothing is downloaded after the failure
    assert not any(h.startswith("/pool/") for h in site.hits)


def test_import_with_user_info(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site.required = "Basic " + base64.b64encode(b"user:s3@cret").decode()
    index = _deb(site.root, "redirect/pool/hello_1.0_all.deb", b"hello", store=False)
    (site.root / "pool").mkdir()
    (site.root / "pool" / "hello_1.0_all.deb").write_bytes(b"hello")
    index += _deb(site.root, "pool/missing_1.0_all.deb", b"missing", store=False)
    _repo(site.root, {"main/binary-amd64/Packages": index.encode()})
    url = f"http://user:s3%40cret@127.0.0.1:{site.port}/"
    import_dir = _run_import(
        tmp_path,
        monkeypatch,
        f"deb-amd64 {url} d main\ndeb-arm64 {url} d main",
        IMPORT_FROM_REPO_FAILURE_ALLOW="true",
    )
    assert [p.name for p in import_dir.iterdir()] == ["hello_1.0_all.deb"]
    # the credentials go to their origin only, not to the redirect target
    assert {(h, a) for h, _, a in site.requests} == {("127.0.0.1", site.required), ("localhost", None)}
    assert ("localhost", "/pool/hello_1.0_all.deb", None) in site.requests
    out = capsys.readouterr().out
    assert "s3%40cret" not in out and "s3@cret" not in out
    shown = f"http://user:***@127.0.0.1:{site.port}/"
    assert f"::warning title=Import failed::Could not download {shown}pool/missing_1.0_all.deb (HTTP 404)." in out
    assert out.count("::warning title=Insecure import-from-repo-url::") == 1
    assert (
        f"::warning title=Insecure import-from-repo-url::{shown} is not HTTPS, imported packages could be tampered "
        "with in transit." in out
    )


@pytest.mark.parametrize(("allow", "level"), [("1", "error"), ("TRUE", "warning")])
def test_import_index_not_in_release_fails(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    allow: str,
    level: str,
) -> None:
    _repo(site.root, {"main/binary-amd64/Packages": _deb(site.root, "pool/a_1.0_all.deb", b"a").encode()})
    # a literal \n separates the lines, other backslashes stay as they are
    repos = f"deb-amd64 {site.url} d main\\ndeb-arm64 {site.url} d main x\\ty"
    if level == "error":
        with pytest.raises(gha.ActionFailed):
            _run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_FAILURE_ALLOW=allow)
    else:
        import_dir = _run_import(tmp_path, monkeypatch, repos, IMPORT_FROM_REPO_FAILURE_ALLOW=allow)
        assert [p.name for p in import_dir.iterdir()] == ["a_1.0_all.deb"]
    out = capsys.readouterr().out
    assert f"::{level} title=Import failed::{site.url}dists/d/main/binary-arm64/Packages is not listed" in out
    assert f"{site.url}dists/d/x\\ty/binary-arm64/Packages is not listed" in out
