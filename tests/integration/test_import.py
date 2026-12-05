"""bin/import.sh and the import -> rebuild round trip, published-url."""

from __future__ import annotations

import fnmatch
import gzip
import os
import re
import shutil
import socket
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal, NamedTuple

import pytest

from .helpers import (
    ROOT,
    Action,
    KeyGen,
    assert_package,
    built_keyrings,
    files_equal,
    gpg,
    has_line,
    kill_agents,
    output_value,
    package_count,
    refute_package,
    refute_package_version,
    run,
    sha256,
)


@pytest.fixture
def imp(action: Action) -> Action:
    """The action environment with the import inputs set to ""."""
    action.setenv(IMPORT_FROM_REPO="", IMPORT_FROM_REPO_REGEX="", IMPORT_FROM_REPO_FAILURE_ALLOW="")
    return action


class Source(NamedTuple):
    """The served source repo (``SOURCE_REPO``, ``HTTP_PORT``)."""

    repo: Path
    port: int

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def sources(self, *archs: str) -> str:
        """IMPORT_FROM_REPO lines ``deb-<arch> <url> testrepo main``."""
        return "\n".join(f"deb-{arch} {self.url} testrepo main" for arch in archs)

    @property
    def hello(self) -> Path:
        return self.repo / "pool/main/h/hello/hello_1.0_amd64.deb"


def serve_source_repo(action: Action) -> Source:
    """Build a repo (hello 1.0 amd64 + arm64, noarch 1.0 all) with bin/repo.sh in its own dirs and serve it."""
    scan = action.tmp / "source-scan"
    scan.mkdir(parents=True, exist_ok=True)
    action.make_deb("hello", "1.0", "amd64", scan)
    action.make_deb("hello", "1.0", "arm64", scan)
    action.make_deb("noarch", "1.0", "all", scan)
    output = action.tmp / "source-output"
    action.run_repo(expect=0, cwd=scan, SCAN_DIR=str(scan), GITHUB_OUTPUT=str(output), ARCHITECTURES="amd64 arm64")
    repo = Path(output_value(output, "dir"))
    return Source(repo, action.serve_dir(repo))


def import_dir() -> Path:
    """IMPORT_DIR exported by the last ``run_import``."""
    value = os.environ["IMPORT_DIR"]
    assert value, "no IMPORT_DIR"
    return Path(value)


@pytest.fixture
def refused_port() -> Iterator[int]:
    """A local port that refuses connections: bound (not listening) for the whole test, so no other test or xdist
    worker can take it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        yield int(s.getsockname()[1])


def one(paths: Iterable[Path]) -> Path:
    """The single path of a glob (``$(find ...)`` expecting one match)."""
    found = list(paths)
    assert len(found) == 1, f"expected one file, found {found}"
    return found[0]


def append(path: Path, text: str) -> None:
    with path.open("a") as file:
        file.write(text)


def test_skips_import_without_import_from_repo_url(imp: Action) -> None:
    assert "::notice title=Skipping::Skipping import" in imp.run_import(expect=0).output


def test_imports_packages_from_an_existing_repo_into_the_import_dir(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)
    assert (import_dir() / "hello_1.0_amd64.deb").is_file()
    assert (import_dir() / "noarch_1.0_all.deb").is_file()
    assert not (import_dir() / "hello_1.0_arm64.deb").exists()
    # scan-dir and working directory stay untouched
    assert not list(imp.scan_dir.rglob("*.deb"))


def test_imports_multiple_architectures(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64", "arm64"))
    imp.run_import(expect=0)
    assert (import_dir() / "hello_1.0_amd64.deb").is_file()
    assert (import_dir() / "hello_1.0_arm64.deb").is_file()


def test_filters_imported_packages_with_import_from_repo_regex(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"), IMPORT_FROM_REPO_REGEX=r"^.*/hello_.*\.deb")
    imp.run_import(expect=0)
    assert (import_dir() / "hello_1.0_amd64.deb").is_file()
    assert not (import_dir() / "noarch_1.0_all.deb").exists()


def test_fails_if_import_from_repo_regex_matches_no_listed_file(imp: Action) -> None:
    # e.g. a v3 pattern for the apt-mirror path: the repo step would drop the previously published packages
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"), IMPORT_FROM_REPO_REGEX=r"^/.*/pool/.*\.deb$")
    output = imp.run_import(expect=1).output
    assert "::warning title=apt-mirror-style import-from-repo-regex::" in output
    assert "::error title=Import failed::None of the " in output
    assert not list(import_dir().iterdir())


def test_fails_on_an_unreachable_repo(imp: Action, refused_port: int) -> None:
    imp.setenv(IMPORT_FROM_REPO=f"deb-amd64 http://127.0.0.1:{refused_port}/ testrepo main")
    imp.run_import(expect=1)


def test_ignores_an_unreachable_repo_with_import_from_repo_failure_allow(imp: Action, refused_port: int) -> None:
    imp.setenv(
        IMPORT_FROM_REPO=f"deb-amd64 http://127.0.0.1:{refused_port}/ testrepo main",
        IMPORT_FROM_REPO_FAILURE_ALLOW="true",
    )
    imp.run_import(expect=0)
    # find "${IMPORT_DIR}" "${SCAN_DIR}" (a missing or empty IMPORT_DIR finds nothing)
    dirs = [imp.scan_dir] + ([Path(os.environ["IMPORT_DIR"])] if os.environ["IMPORT_DIR"] else [])
    assert not [deb for d in dirs if d.exists() for deb in d.rglob("*.deb")]


def test_uses_a_fresh_import_dir_and_never_deletes_an_inherited_import_dir(imp: Action) -> None:
    # e.g. a job-level env, it must neither be deleted nor used
    precious = imp.tmp / "precious"
    precious.mkdir()
    (precious / "keep_1.0_amd64.deb").touch()
    imp.setenv(IMPORT_DIR=str(precious))
    imp.run_import(expect=0)
    assert (precious / "keep_1.0_amd64.deb").is_file()
    assert os.environ["IMPORT_DIR"] != str(precious)
    assert os.environ["IMPORT_DIR"].startswith(f"{imp.tmpdir}/")
    assert import_dir().is_dir()
    assert not list(import_dir().iterdir())


def test_publishes_a_new_keyring_version_after_a_key_update_the_old_one_stays_installable(imp: Action) -> None:
    # 2020-01-01 00:00:00 and 2021-06-01 12:00:00 UTC
    imp.dated_gpg("key", 1577836800, "--quick-gen-key", "Dated <dated@example.invalid>", "ed25519", "sign", "20y")
    imp.setenv(SIGNING_KEY=imp.dated_key("key", "export-secret-keys"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)

    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)
    imp.dated_gpg("key", 1622548800, "--quick-set-expire", imp.dated_key("key", "fingerprint"), "0")
    imp.setenv(SIGNING_KEY=imp.dated_key("key", "export-secret-keys"))
    output = imp.run_repo(expect=0).output
    assert "Package not replaced" not in output
    assert "Keyring package kept" not in output
    repo = imp.repo_dir()
    packages = repo / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "testrepo-keyring", "1:2020-01-01.000000")
    assert_package(packages, "testrepo-keyring", "1:2021-06-01.120000")
    new_keyring = imp.tmp / "new-keyring"
    run(
        "dpkg-deb",
        "-x",
        one((repo / "pool").rglob("testrepo-keyring_2021-06-01.120000_all.deb")),
        new_keyring,
        expect=0,
    )
    key_file = new_keyring / "etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg"
    assert key_file.read_bytes() == imp.dated_public_key("key")
    imp.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_rebuilds_a_signed_repo_from_an_imported_one_and_adds_new_packages(imp: Action, gen_key: KeyGen) -> None:
    imp.setenv(SIGNING_KEY=gen_key("plain"))
    source = serve_source_repo(imp)
    # signed source repo must not leak its gpg-agent into the rebuild
    kill_agents(imp.gnupghome)

    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)
    imported_keyring = one(import_dir().rglob("testrepo-keyring_*.deb"))
    assert imported_keyring.is_file()

    imp.make_deb("hello", "2.0", "amd64")
    assert "Package not replaced" not in imp.run_repo(expect=0).output
    repo = imp.repo_dir()
    imp.verify_signature(repo, "testrepo", repo / "gpg.key")
    packages = repo / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "hello", "1.0")
    assert_package(packages, "hello", "2.0")
    assert_package(packages, "noarch", "1.0")
    assert package_count(packages, "testrepo-keyring") == 1
    # the rebuilt keyring package is byte-identical to the published one (reproducible)
    rebuilt_keyrings = built_keyrings(imp.tmpdir)
    assert len(rebuilt_keyrings) >= 2
    for rebuilt_keyring in rebuilt_keyrings:
        assert files_equal(imported_keyring, rebuilt_keyring), rebuilt_keyring
    assert files_equal(imported_keyring, one((repo / "pool").rglob("testrepo-keyring_*.deb")))


def test_keeps_the_published_package_over_a_rebuild_with_the_same_name_version_and_architecture(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)

    # rebuild hello 1.0 with different content, sorting first within scan-dir
    (imp.scan_dir / "0").mkdir()
    rebuilt = imp.rebuild_changed_deb("hello", "1.0", "amd64", imp.scan_dir / "0")
    rebuilt_sha = sha256(rebuilt)
    assert not files_equal(import_dir() / "hello_1.0_amd64.deb", rebuilt)

    message = (
        "title=Package not replaced::hello 1.0 (amd64): 0/hello_1.0_amd64.deb in scan-dir differs from the published "
        "copy (imported), which is kept."
    )
    assert f"::warning {message}" in imp.run_repo(expect=0).output
    assert files_equal(import_dir() / "hello_1.0_amd64.deb", imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")
    # the rebuild in scan-dir is left alone
    assert sha256(rebuilt) == rebuilt_sha

    # fail-on-changed-package: same situation fails, nothing is published
    imp.setenv(FAIL_ON_CHANGED_PACKAGE="true")
    imp.github_output.write_text("")
    output = imp.run_repo(expect=1).output
    assert f"::error {message}" in output
    assert "::error title=Changed packages::1 package(s) differ" in output
    assert imp.gh_output("dir") == ""


def test_rebuilds_an_unsigned_repo_from_an_imported_signed_one_without_its_keyring(
    imp: Action, gen_key: KeyGen
) -> None:
    imp.setenv(SIGNING_KEY=gen_key("plain"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)

    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)

    imp.setenv(SIGNING_KEY="", ALLOW_UNSIGNED="true")
    imp.run_repo(expect=0)
    repo = imp.repo_dir()
    packages = repo / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "hello", "1.0")
    refute_package(packages, "testrepo-keyring")
    assert not (repo / "gpg.key").exists()


def test_works_with_spaces_in_the_temp_dir_and_a_scan_dir_different_from_the_working_directory(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    tmpdir, scan_dir, cwd = imp.tmp / "tmp with space", imp.tmp / "scan with space", imp.tmp / "cwd"
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"), TMPDIR=str(tmpdir), SCAN_DIR=str(scan_dir))
    for d in (cwd, scan_dir, tmpdir):
        d.mkdir()
    imp.run_import(expect=0, cwd=cwd)
    assert (import_dir() / "hello_1.0_amd64.deb").is_file()
    assert not list(cwd.iterdir())

    imp.make_deb("new", "1.0", "amd64", scan_dir)
    imp.run_repo(expect=0, cwd=cwd)
    packages = imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "hello", "1.0")
    assert_package(packages, "new", "1.0")


def test_fails_with_a_missing_scan_dir_even_if_packages_were_imported(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    typo = imp.tmp / "typo"
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"), SCAN_DIR=str(typo))
    imp.run_import(expect=0)
    assert (import_dir() / "hello_1.0_amd64.deb").is_file()
    assert not typo.exists()
    assert "::error title=Missing scan-dir::" in imp.run_repo(expect=1).output


def gen_one_and_two(action: Action) -> None:
    """Key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)."""
    action.dated_gpg("one", 1577836800, "--quick-gen-key", "One <one@example.invalid>", "ed25519", "sign", "20y")
    action.dated_gpg("two", 1609459200, "--quick-gen-key", "Two <two@example.invalid>", "ed25519", "sign", "20y")


def test_publishes_a_higher_keyring_version_after_removing_a_key_also_via_import(imp: Action) -> None:
    gen_one_and_two(imp)
    imp.setenv(SIGNING_KEY=imp.dated_keys("one", "two"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)

    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64"))
    imp.run_import(expect=0)
    published = one(import_dir().rglob("testrepo-keyring_*.deb"))
    assert run("dpkg-deb", "-f", published, "Version", expect=0).output.strip() == "1:2021-01-01.000000"

    imp.setenv(SIGNING_KEY=imp.dated_keys("two"))
    assert "::notice title=Keyring version bumped::" in imp.run_repo(expect=0).output
    packages = imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "testrepo-keyring", "1:2021-01-01.000000")
    assert_package(packages, "testrepo-keyring", "1:2021-01-01.000001")
    deb = one((imp.repo_dir() / "pool").rglob("testrepo-keyring_2021-01-01.000001_all.deb"))
    contents = run("dpkg-deb", "-c", deb, expect=0).output
    assert "testrepo-keyring-1609459200.gpg" in contents
    assert "testrepo-keyring-1577836800.gpg" not in contents


def test_the_import_from_repo_regex_example_of_the_readme_keeps_arm64_and_the_keyring_package(
    imp: Action, gen_key: KeyGen
) -> None:
    examples = re.findall(r"^ *import-from-repo-regex: '(.*)'$", (ROOT / "README.md").read_text(), re.MULTILINE)
    assert examples
    regex = "\n".join(examples)
    # action.yml shows the same example (grep -F: any of the lines)
    action_yml = (ROOT / "action.yml").read_text()
    assert any(example in action_yml for example in examples)
    imp.setenv(SIGNING_KEY=gen_key("plain"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64", "arm64"), IMPORT_FROM_REPO_REGEX=regex)
    imp.run_import(expect=0)
    assert (import_dir() / "hello_1.0_arm64.deb").is_file()
    assert (import_dir() / "noarch_1.0_all.deb").is_file()
    assert list(import_dir().rglob("testrepo-keyring_*_all.deb"))
    assert not (import_dir() / "hello_1.0_amd64.deb").exists()
    imp.setenv(ARCHITECTURES="amd64 arm64")
    assert "Published keyring package not imported" not in imp.run_repo(expect=0).output


# --- published-url ---------------------------------------------------------------


def changed_rebuild(action: Action, source: Source) -> None:
    """Rebuild hello 1.0 of the source repo with different content into scan-dir."""
    rebuilt = action.rebuild_changed_deb("hello", "1.0", "amd64", action.scan_dir)
    assert not files_equal(source.hello, rebuilt)


def not_replaced(source: Source, file: str = "hello_1.0_amd64.deb") -> str:
    return (
        f"::warning title=Package not replaced::hello 1.0 (amd64): {file} in scan-dir differs from the published copy "
        f"({source.url}), which is kept."
    )


def test_published_url_keeps_the_published_package_over_a_changed_rebuild_without_import(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    # without trailing slash, like the base_url of actions/configure-pages
    imp.setenv(PUBLISHED_URL=f"http://127.0.0.1:{source.port}")
    assert not_replaced(source) in imp.run_repo(expect=0).output
    assert files_equal(source.hello, imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")
    # unchanged published packages are not downloaded
    assert not (imp.repo_dir() / "pool/main/n/noarch").exists()


def test_published_url_detects_architectures_of_this_runs_packages_not_of_the_published_index(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    # published: hello amd64 + arm64, noarch. Rebuilt: a changed hello amd64 only
    changed_rebuild(imp, source)
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "Detected architectures: amd64\n" in output
    assert "::warning title=Package not replaced::hello 1.0 (amd64)" in output
    repo = imp.repo_dir()
    # arm64 of the published index is not listed (it would be an empty binary-arm64 without import), the downloaded
    # published copy of the rebuild is added
    assert has_line(repo / "dists/testrepo/Release", "Architectures: amd64")
    assert files_equal(source.hello, repo / "pool/main/h/hello/hello_1.0_amd64.deb")
    assert not (repo / "dists/testrepo/main/binary-arm64").exists()


def test_published_url_the_downloaded_keyring_package_adds_no_architecture_signed(imp: Action, gen_key: KeyGen) -> None:
    imp.setenv(SIGNING_KEY=gen_key("plain"))
    source = serve_source_repo(imp)
    imp.make_deb("other", "1.0", "i386")
    imp.setenv(PUBLISHED_URL=source.url)
    assert "Detected architectures: i386\n" in imp.run_repo(expect=0).output
    repo = imp.repo_dir()
    assert has_line(repo / "dists/testrepo/Release", "Architectures: i386")
    # the published keyring package (same keys) is kept and published for i386
    keyring = one((source.repo / "pool").rglob("testrepo-keyring_*_all.deb"))
    assert files_equal(keyring, repo / "pool/main/t/testrepo-keyring" / keyring.name)
    assert_package(repo / "dists/testrepo/main/binary-i386/Packages", "testrepo-keyring")
    imp.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_published_url_with_fail_on_changed_package_fails_for_a_changed_rebuild(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true", FAIL_ON_CHANGED_PACKAGE="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    imp.setenv(PUBLISHED_URL=source.url)
    assert "::error title=Changed packages::1 package(s) differ" in imp.run_repo(expect=1).output
    assert imp.gh_output("dir") == ""


def test_published_url_accepts_an_unchanged_rebuild_silently(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    shutil.copy(source.hello, imp.scan_dir)
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "Package not replaced" not in output
    assert "published packages are not checked" not in output
    assert_package(imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages", "hello", "1.0")


def test_published_url_defaults_to_the_first_import_from_repo_url(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    # no import run, the URL alone enables the check
    imp.setenv(IMPORT_FROM_REPO=source.sources("amd64", "arm64"))
    assert not_replaced(source) in imp.run_repo(expect=0).output
    assert files_equal(source.hello, imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")


def test_published_url_without_a_published_repo_first_run_only_notices(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    site = imp.tmp / "empty-site"
    site.mkdir()
    port = imp.serve_dir(site)
    imp.make_deb("hello", "1.0", "amd64")
    imp.setenv(PUBLISHED_URL=f"http://127.0.0.1:{port}/")
    assert "::notice title=No published repository::" in imp.run_repo(expect=0).output
    assert_package(imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages", "hello", "1.0")


def test_published_url_unreachable_only_warns(imp: Action, refused_port: int) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    imp.make_deb("hello", "1.0", "amd64")
    imp.setenv(PUBLISHED_URL=f"http://127.0.0.1:{refused_port}/")
    assert "::warning title=Published repository unavailable::" in imp.run_repo(expect=0).output


def test_published_url_provides_the_published_keyring_for_the_version_check_without_import(imp: Action) -> None:
    gen_one_and_two(imp)
    imp.setenv(SIGNING_KEY=imp.dated_keys("one", "two"))
    source = serve_source_repo(imp)
    imp.setenv(SIGNING_KEY=imp.dated_keys("two"), PUBLISHED_URL=source.url)
    assert "::notice title=Keyring version bumped::" in imp.run_repo(expect=0).output
    packages = imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages"
    # the new keyring is higher, the published one ships other keys and is not republished
    assert_package(packages, "testrepo-keyring", "1:2021-01-01.000001")
    refute_package_version(packages, "testrepo-keyring", "1:2021-01-01.000000")


def fix_release(repo: Path) -> None:
    """Rewrite the SHA256 entries of a Release after editing its indexes."""
    dist = repo / "dists/testrepo"
    release = dist / "Release"
    lines = release.read_text().split("\n")
    in_sha = False
    for i, line in enumerate(lines):
        if line.startswith("SHA256:"):
            in_sha = True
            continue
        if line[:1] not in (" ", ""):
            in_sha = False
        fields = line.split()
        if in_sha and len(fields) == 3 and (dist / fields[2]).is_file():
            index = dist / fields[2]
            lines[i] = f" {sha256(index)} {index.stat().st_size} {fields[2]}"
    release.write_text("\n".join(lines))


def test_published_url_warns_about_plain_http(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    imp.make_deb("new", "1.0", "amd64")
    imp.setenv(PUBLISHED_URL=source.url)
    assert "::warning title=Insecure published-url::" in imp.run_repo(expect=0).output


def test_published_url_ignores_an_index_not_signed_by_signing_key(imp: Action, gen_key: KeyGen) -> None:
    # published unsigned, now signed: nothing to verify the index with
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    imp.setenv(ALLOW_UNSIGNED="", SIGNING_KEY=gen_key("plain"), PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "::warning title=Published repository not verified::" in output
    assert "Package not replaced" not in output


def test_published_url_ignores_an_index_signed_by_another_key_its_keyring_is_not_published(
    imp: Action, gen_key: KeyGen
) -> None:
    imp.dated_gpg(
        "foreign", 1577836800, "--quick-gen-key", "Foreign <foreign@example.invalid>", "ed25519", "sign", "20y"
    )
    imp.setenv(SIGNING_KEY=imp.dated_keys("foreign"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)
    imp.setenv(SIGNING_KEY=gen_key("plain"), PUBLISHED_URL=source.url)
    assert "::warning title=Published repository not verified::" in imp.run_repo(expect=0).output
    packages = imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages"
    assert package_count(packages, "testrepo-keyring") == 1
    refute_package_version(packages, "testrepo-keyring", "1:2020-01-01.000000")


def test_published_url_fails_if_a_listed_package_cannot_be_downloaded(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    source.hello.unlink()
    imp.setenv(PUBLISHED_URL=source.url)
    assert (
        f"::error title=Published package unavailable::Could not download {source.url}pool/main/h/hello/"
        "hello_1.0_amd64.deb (HTTP 404)"
    ) in imp.run_repo(expect=1).output


def test_published_url_fails_if_a_listed_package_does_not_match_the_index(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    shutil.copyfile(imp.scan_dir / "hello_1.0_amd64.deb", source.hello)
    imp.setenv(PUBLISHED_URL=source.url)
    assert "does not match the SHA256 of the published index" in imp.run_repo(expect=1).output


def test_published_url_uses_a_compressed_index_if_the_plain_one_is_missing(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    for packages in (source.repo / "dists").rglob("Packages"):
        packages.unlink()
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "::warning title=Package not replaced::hello 1.0 (amd64)" in output
    assert "are not checked" not in output


def test_published_url_skips_an_index_that_does_not_match_the_release(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    # e.g. a stale CDN copy of the index
    for index in (source.repo / "dists").rglob("Packages*"):
        if fnmatch.fnmatch(str(index), "*binary-amd64*") and index.is_file():
            append(index, "stale\n")
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert (
        f"::warning title=Published repository unavailable::Could not fetch {source.url}dists/testrepo/main/"
        "binary-amd64/Packages matching the published Release"
    ) in output
    assert "Package not replaced" not in output


def test_published_url_skips_index_entries_with_missing_fields(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    for index in sorted((source.repo / "dists/testrepo/main").glob("binary-*/Packages")):
        # noarch loses its SHA256
        package, kept = "", []
        for line in index.read_text().split("\n"):
            if line.startswith("Package: "):
                package = line.split()[1]
            if not (package == "noarch" and line.startswith("SHA256: ")):
                kept.append(line)
        index.write_text("\n".join(kept))
        Path(f"{index}.gz").write_bytes(gzip.compress(index.read_bytes(), compresslevel=9))
    fix_release(source.repo)
    imp.make_deb("noarch", "1.0", "all")
    rebuilt = imp.rebuild_changed_deb("noarch", "1.0", "all", imp.scan_dir)
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    # the index was used, only the incomplete entry is ignored
    assert "are not checked" not in output
    assert "Package not replaced" not in output
    assert files_equal(rebuilt, imp.repo_dir() / "pool/main/n/noarch/noarch_1.0_all.deb")


def test_published_url_follows_redirects(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    changed_rebuild(imp, source)
    redirect_port = imp.serve_redirect(source.port)
    imp.setenv(PUBLISHED_URL=f"http://127.0.0.1:{redirect_port}/")
    assert "::warning title=Package not replaced::hello 1.0 (amd64)" in imp.run_repo(expect=0).output
    assert files_equal(source.hello, imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")


def test_published_url_together_with_an_existing_reprepro_state(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    # the reprepro state of the published repo, kept in scan-dir
    state = next(p for p in imp.tmpdir.glob("*/.repo") if p.is_dir())
    run("cp", "-R", state, imp.scan_dir / ".repo", expect=0)
    changed_rebuild(imp, source)
    imp.setenv(PUBLISHED_URL=source.url)
    assert (
        "::warning title=Package not replaced::hello 1.0 (amd64): hello_1.0_amd64.deb in scan-dir differs from the "
        "published copy"
    ) in imp.run_repo(expect=0).output
    assert files_equal(source.hello, imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")


def subkey_signing_key(action: Action, name: str, epoch: int) -> None:
    """Signing key whose primary can only certify, signing uses a subkey."""
    action.dated_gpg(name, epoch, "--quick-gen-key", f"{name} <{name}@example.invalid>", "ed25519", "cert", "0")
    action.dated_gpg(name, epoch + 1, "--quick-add-key", action.dated_key(name, "fingerprint"), "ed25519", "sign", "0")


def test_published_url_verifies_an_index_signed_by_a_signing_subkey(imp: Action) -> None:
    subkey_signing_key(imp, "sub", 1577836800)
    imp.setenv(SIGNING_KEY=imp.dated_keys("sub"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)
    changed_rebuild(imp, source)
    imp.setenv(PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "Published repository not verified" not in output
    # the signed, verified path keeps the published package
    assert "::warning title=Package not replaced::hello 1.0 (amd64)" in output
    assert files_equal(source.hello, imp.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb")
    imp.verify_signature(imp.repo_dir(), "testrepo", imp.repo_dir() / "gpg.key")


def test_published_url_bumps_the_keyring_after_removing_a_subkey_signed_key_without_import(imp: Action) -> None:
    # key material: one 2020-01-01 00:00:01, two 2021-01-01 00:00:01 (UTC)
    subkey_signing_key(imp, "one", 1577836800)
    subkey_signing_key(imp, "two", 1609459200)
    imp.setenv(SIGNING_KEY=imp.dated_keys("one", "two"))
    source = serve_source_repo(imp)
    kill_agents(imp.gnupghome)
    imp.setenv(SIGNING_KEY=imp.dated_keys("two"), PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "Published repository not verified" not in output
    assert "::notice title=Keyring version bumped::" in output
    assert_package(
        imp.repo_dir() / "dists/testrepo/main/binary-amd64/Packages", "testrepo-keyring", "1:2021-01-01.000002"
    )


def test_published_url_warns_about_a_release_without_components_or_architectures(imp: Action) -> None:
    imp.setenv(ALLOW_UNSIGNED="true")
    source = serve_source_repo(imp)
    release = source.repo / "dists/testrepo/Release"
    release.write_text(
        "".join(line for line in release.read_text().splitlines(keepends=True) if not line.startswith("Components:"))
    )
    imp.make_deb("new", "1.0", "amd64")
    imp.setenv(PUBLISHED_URL=source.url)
    assert "lists no Components or Architectures, published packages are not checked" in imp.run_repo(expect=0).output


def dated_subkey(action: Action, name: str) -> str:
    """Fingerprint of the first subkey of a dated key."""
    listing = gpg(action.dated_home(name), "--with-colons", "--with-subkey-fingerprints", "--list-keys").decode()
    want = False
    for line in listing.splitlines():
        fields = line.split(":")
        if fields[0] == "sub":
            want = True
        elif fields[0] == "fpr" and want:
            return fields[9]
    pytest.fail(f"no subkey of {name}", pytrace=False)


def published_with_unusable_subkey(action: Action, mode: Literal["revoke", "expire"]) -> Source:
    """Publish with a subkey-signed key, then make that subkey unusable and add a new signing subkey."""
    subkey_signing_key(action, "sub", 1577836800)
    action.setenv(SIGNING_KEY=action.dated_keys("sub"))
    source = serve_source_repo(action)
    kill_agents(action.gnupghome)
    fpr = action.dated_key("sub", "fingerprint")
    subkey = dated_subkey(action, "sub")
    if mode == "revoke":
        gpg(
            action.dated_home("sub"),
            *("--batch", "--command-fd", "0", "--pinentry-mode", "loopback", "--passphrase", "", "--edit-key", fpr),
            input=f"key {subkey}\nrevkey\ny\n0\n\ny\nsave\n",
        )
    else:
        # expired one day after 2020-01-01 00:00:02
        action.dated_gpg("sub", 1577836802, "--quick-set-expire", fpr, "1d", subkey)
    action.dated_gpg("sub", 1577836803, "--quick-add-key", fpr, "ed25519", "sign", "0")
    action.setenv(SIGNING_KEY=action.dated_keys("sub"))
    changed_rebuild(action, source)
    return source


def assert_not_verified(action: Action, source: Source) -> None:
    action.setenv(PUBLISHED_URL=source.url)
    output = action.run_repo(expect=0).output
    assert "::warning title=Published repository not verified::" in output
    assert "Package not replaced" not in output


def test_published_url_does_not_accept_an_index_signed_by_a_revoked_subkey(imp: Action) -> None:
    assert_not_verified(imp, published_with_unusable_subkey(imp, "revoke"))


def test_published_url_does_not_accept_an_index_signed_by_an_expired_subkey(imp: Action) -> None:
    assert_not_verified(imp, published_with_unusable_subkey(imp, "expire"))


def test_published_url_accepts_an_index_signed_by_a_revoked_subkey_and_a_valid_key_together(imp: Action) -> None:
    source = published_with_unusable_subkey(imp, "revoke")
    # the published Release gets an additional signature of a second, valid key
    imp.dated_gpg("other", 1577836900, "--quick-gen-key", "Other <other@example.invalid>", "ed25519", "sign", "0")
    release = source.repo / "dists/testrepo/Release"
    signatures = imp.tmp / "other.sig"
    gpg(imp.dated_home("other"), "--batch", "--quiet", "--armor", "--detach-sign", "-o", signatures, release)
    append(Path(f"{release}.gpg"), signatures.read_text())
    imp.setenv(SIGNING_KEY=imp.dated_keys("sub", "other"), PUBLISHED_URL=source.url)
    output = imp.run_repo(expect=0).output
    assert "Published repository not verified" not in output
    assert "::warning title=Package not replaced::hello 1.0 (amd64)" in output
