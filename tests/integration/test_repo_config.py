"""bin/repo.sh: inputs and paths, config files, architectures, components, packages, override/section/priority,
changed packages and outputs."""

from __future__ import annotations

import gzip
import shutil
import stat
from pathlib import Path

from .helpers import (
    Action,
    KeyGen,
    assert_package,
    has_line,
    package_count,
    refute_package,
    refute_package_version,
    run,
    sha256,
    which,
)
from .repo_helpers import (
    AMD64,
    CONF,
    RELEASE,
    changed_package_in_db,
    conf_dir,
    matches_glob,
    packages_index,
    plain_fingerprint,
    plain_key,
    readme_summary,
    run_signed,
    same_version_keyring,
    sources_index,
    stanza_field,
    write_conf,
)


def sources_has_package(repo: Path, name: str, codename: str = "testrepo") -> bool:
    """The gzipped Sources index of the distribution lists package ``name``."""
    sources = gzip.decompress((repo / f"dists/{codename}/main/source/Sources.gz").read_bytes()).decode()
    return f"Package: {name}" in sources.splitlines()


def write_conf_files(action: Action, *codenames: str) -> None:
    """conf/distributions as a directory with one ``<codename>.conf`` per codename."""
    directory = conf_dir(action) / "distributions"
    directory.mkdir()
    for codename in codenames:
        (directory / f"{codename}.conf").write_text(f"Codename: {codename}\nComponents: main\nArchitectures: amd64\n")


def pool_checksums(repo: Path) -> list[tuple[str, str]]:
    """Sorted (sha256, path relative to the repo) of all pool files."""
    return sorted((sha256(p), str(p.relative_to(repo))) for p in (repo / "pool").rglob("*") if p.is_file())


CHANGED_MESSAGE = (
    "title=Package not replaced::hello 1.0 (amd64): new/hello_1.0_amd64.deb in scan-dir differs from the published "
    "copy (reprepro state in scan-dir/.repo), which is kept."
)


def assert_my_override_respected(action: Action, distributions: str) -> None:
    """Existing config ``distributions`` referencing conf/my-override (bare: games/important), the inputs utils/extra
    must not override it."""
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    write_conf(action, distributions)
    (conf_dir(action) / "my-override").write_text("bare Section games\nbare Priority important\n")
    action.make_deb("bare", "1.0", "amd64", fields="")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "bare", "Section") == "games"
    assert stanza_field(packages, "bare", "Priority") == "important"


# --- inputs and paths -------------------------------------------------------------------------------------------------


def test_fails_without_repo_name(action: Action) -> None:
    action.setenv(REPO_NAME=None, ALLOW_UNSIGNED="true")
    assert "REPO_NAME" in action.run_repo(expect=1).output


def test_does_not_modify_scan_dir(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64", action.scan_dir / "sub")

    def listing() -> list[str]:
        return sorted(run("find", action.scan_dir, "-printf", "%P %s\n", expect=0).output.splitlines())

    before = listing()
    action.run_repo(expect=0)
    assert listing() == before


def test_fails_with_a_non_existing_scan_dir(action: Action) -> None:
    scan = action.tmp / "does-not-exist"
    action.setenv(ALLOW_UNSIGNED="true", SCAN_DIR=str(scan))
    assert "::error title=Missing scan-dir::" in action.run_repo(expect=1).output
    assert not scan.exists()


def test_creates_an_empty_repo_from_an_empty_scan_dir(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert (repo / RELEASE).is_file()
    packages = repo / AMD64
    assert not packages.exists() or packages.stat().st_size == 0


def test_re_running_on_the_previous_state_adds_nothing_and_keeps_the_repo_valid(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    first = action.repo_dir()
    pool_first = pool_checksums(first)

    action.reuse_state()
    assert "Adding" not in action.run_repo(expect=0).output
    second = action.repo_dir()
    assert second != first
    assert pool_checksums(second) == pool_first
    assert (first / AMD64).read_bytes() == (second / AMD64).read_bytes()
    assert (first / "gpg.key").read_bytes() == (second / "gpg.key").read_bytes()
    action.verify_signature(second, "testrepo", second / "gpg.key")


def test_works_with_spaces_in_tmpdir_and_scan_dir_signed(action: Action, gen_key: KeyGen) -> None:
    tmpdir, scan_dir = action.tmp / "tmp with space", action.tmp / "scan with space"
    action.setenv(SIGNING_KEY=plain_key(gen_key), TMPDIR=str(tmpdir), SCAN_DIR=str(scan_dir))
    tmpdir.mkdir(parents=True)
    scan_dir.mkdir(parents=True)
    action.make_deb("hello", "1.0", "amd64", scan_dir / "sub dir")
    action.run_repo(expect=0, cwd=scan_dir)
    repo = action.repo_dir()
    assert str(repo).startswith(f"{tmpdir}/")
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    packages = repo / "dists/testrepo/main/binary-amd64/Packages"
    assert_package(packages, "hello")
    assert_package(packages, "testrepo-keyring")


def test_works_with_spaces_in_an_existing_state_and_missing_pool_files(action: Action) -> None:
    tmpdir, scan_dir = action.tmp / "tmp with space", action.tmp / "scan with space"
    action.setenv(ALLOW_UNSIGNED="true", TMPDIR=str(tmpdir), SCAN_DIR=str(scan_dir))
    state = scan_dir / ".repo/testrepo"
    tmpdir.mkdir(parents=True)
    (state / "conf").mkdir(parents=True)
    (state / "conf/distributions").write_text(CONF)
    action.make_deb("gone", "1.0", "amd64", action.tmp / "old")
    action.run("reprepro", "-b", state, "includedeb", "testrepo", action.tmp / "old/gone_1.0_amd64.deb", expect=0)
    shutil.rmtree(state / "pool")
    action.make_deb("hello", "1.0", "amd64", scan_dir)
    action.run_repo(expect=0, cwd=scan_dir)
    packages = packages_index(action)
    assert_package(packages, "hello")
    refute_package(packages, "gone")


def test_ignores_packages_in_the_former_default_import_dir(action: Action) -> None:
    runner_temp = action.tmp / "runner"
    action.setenv(ALLOW_UNSIGNED="true", RUNNER_TEMP=str(runner_temp))
    action.make_deb("stale", "1.0", "amd64", runner_temp / "apt-repo-action-import")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert_package(packages, "hello")
    refute_package(packages, "stale")


def test_fails_with_a_set_but_missing_import_dir(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", IMPORT_DIR=str(action.tmp / "does-not-exist"))
    assert "::error title=Missing import dir::" in action.run_repo(expect=1).output


# --- config files -----------------------------------------------------------------------------------------------------


def test_applies_origin_suite_label_codename_components_and_architectures(action: Action) -> None:
    action.setenv(
        ALLOW_UNSIGNED="true",
        ORIGIN="my-origin",
        SUITE="stable",
        LABEL="my-label",
        CODENAME="noble",
        COMPONENTS="contrib",
        ARCHITECTURES="amd64 arm64",
    )
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "1.0", "arm64")
    action.make_deb("noarch", "2.0", "all")
    action.run_repo(expect=0)

    repo = action.repo_dir()
    release = repo / "dists/noble/Release"
    for line in (
        "Origin: my-origin",
        "Suite: stable",
        "Label: my-label",
        "Codename: noble",
        "Components: contrib",
        "Architectures: amd64 arm64",
    ):
        assert has_line(release, line), line
    for arch in ("amd64", "arm64"):
        packages = repo / f"dists/noble/contrib/binary-{arch}/Packages"
        assert_package(packages, "hello", "1.0")
        # arch all packages are published for every architecture
        assert_package(packages, "noarch", "2.0")


def test_uses_an_existing_repo_config_from_scan_dir(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Origin: from-config\nCodename: testrepo\nComponents: main\nArchitectures: amd64\n")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Origin: from-config")


def test_supports_conf_distributions_as_a_directory_of_conf_files(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key), CODENAME="one")
    write_conf_files(action, "one", "two")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    # SignWith is added to all distributions
    action.verify_signature(repo, "one", repo / "gpg.key")
    action.verify_signature(repo, "two", repo / "gpg.key")
    assert_package(repo / "dists/one/main/binary-amd64/Packages", "hello")


# --- architectures ----------------------------------------------------------------------------------------------------


def test_detects_architectures_from_the_packages(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    action.make_deb("hello", "1.0", "arm64")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("noarch", "2.0", "all")
    action.make_dsc("srcpkg", "1.0")
    output = action.run_repo(expect=0).output
    assert "Detected architectures: amd64 arm64 source" in output
    repo = action.repo_dir()
    # reprepro lists no "source" in the Release Architectures, but exports the Sources index
    assert has_line(repo / RELEASE, "Architectures: amd64 arm64")
    assert sources_has_package(repo, "srcpkg")
    for arch in ("amd64", "arm64"):
        assert_package(repo / f"dists/testrepo/main/binary-{arch}/Packages", "hello", "1.0")
        assert_package(repo / f"dists/testrepo/main/binary-{arch}/Packages", "noarch", "2.0")


def test_detects_imported_architectures(action: Action) -> None:
    import_dir = action.tmp / "import"
    action.setenv(ALLOW_UNSIGNED="true", IMPORT_DIR=str(import_dir))
    action.make_deb("old", "1.0", "i386", import_dir)
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 i386")


def test_falls_back_to_amd64_for_arch_independent_packages_only(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("noarch", "2.0", "all")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")


def test_appends_detected_architectures_to_an_existing_config(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, CONF)
    action.make_deb("hello", "1.0", "arm64")
    assert "Added arm64 to Architectures" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    assert has_line(repo / RELEASE, "Architectures: amd64 arm64")
    assert_package(repo / "dists/testrepo/main/binary-arm64/Packages", "hello", "1.0")


def test_an_architectures_input_is_not_extended(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", ARCHITECTURES="amd64")
    write_conf(action, CONF)
    action.make_deb("hello", "1.0", "amd64")
    assert "Detected architectures" not in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")


def test_appends_detected_architectures_only_to_the_stanza_of_the_codename(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(
        action,
        "Codename: other\nComponents: main\nArchitectures: amd64 arm64\n\n"
        "Codename: testrepo\nComponents: main\nArchitectures: amd64\n",
    )
    action.make_deb("hello", "1.0", "arm64")
    action.make_deb("hello", "1.0", "i386")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    # arm64 of the other stanza does not count, i386 is not added to it
    assert has_line(repo / RELEASE, "Architectures: amd64 arm64 i386")
    assert has_line(repo / "dists/other/Release", "Architectures: amd64 arm64")


def test_appends_detected_architectures_only_to_the_conf_file_of_the_codename(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf_files(action, "other", "testrepo")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert has_line(repo / RELEASE, "Architectures: amd64 arm64")
    assert has_line(repo / "dists/other/Release", "Architectures: amd64")


def test_appends_detected_architectures_to_a_lowercase_field_without_space(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "codename: testrepo\ncomponents: main\narchitectures:amd64\n")
    action.make_deb("hello", "1.0", "arm64")
    assert "Added arm64 to Architectures of testrepo" in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_adds_a_missing_architectures_field_to_the_stanza_of_the_codename(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\nComponents: main\n# comment\n")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: arm64")


def test_architectures_on_a_continuation_line_are_not_appended_again(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\nComponents: main\nArchitectures: amd64\n# comment\n arm64\n")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "1.0", "arm64")
    assert "title=Architecture added" not in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_a_whitespace_only_line_does_not_end_the_stanza_like_reprepro(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\n")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "1.0", "arm64")
    output = action.run_repo(expect=0).output
    assert "Added arm64 to Architectures of testrepo" in output
    assert "Added amd64" not in output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_appends_detected_architectures_for_a_codename_on_a_continuation_line(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename:\n testrepo\nComponents: main\nArchitectures: amd64\n")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_architectures_in_comments_do_not_count_added_ones_go_before_the_comment_like_reprepro(
    action: Action,
) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo # x\nComponents: main\nArchitectures: amd64 # arm64\n # i386\n")
    action.make_deb("hello", "1.0", "arm64")
    action.make_deb("hello", "1.0", "i386")
    output = action.run_repo(expect=0).output
    assert "Added arm64 to Architectures of testrepo" in output
    assert "Added i386 to Architectures of testrepo" in output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64 i386")


def test_a_comment_may_start_within_a_word_like_reprepro(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\nComponents: main\nArchitectures: amd64 arm64#x\n")
    action.make_deb("hello", "1.0", "arm64")
    assert "title=Architecture added" not in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_appends_detected_architectures_to_a_crlf_config(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\r\nComponents: main\r\nArchitectures: amd64\r\n")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_appends_source_for_a_source_package_to_an_existing_config(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    write_conf(action, CONF)
    action.make_dsc("srcpkg", "1.0")
    assert "Added source to Architectures of testrepo" in action.run_repo(expect=0).output
    assert sources_has_package(action.repo_dir(), "srcpkg")


def test_a_new_config_of_source_packages_only_gets_amd64(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    action.make_dsc("srcpkg", "1.0")
    assert "Detected architectures: source" in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")
    assert sources_has_package(action.repo_dir(), "srcpkg")


def test_the_amd64_fallback_is_not_appended_to_an_existing_config(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, "Codename: testrepo\nComponents: main\nArchitectures: arm64\n")
    action.make_deb("noarch", "2.0", "all")
    output = action.run_repo(expect=0).output
    assert "Detected architectures: none" in output
    assert "title=Architecture added" not in output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: arm64")


def test_an_architectures_input_may_span_several_lines(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", ARCHITECTURES="amd64\narm64\n")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")


def test_signed_detected_architectures_the_keyring_package_adds_none(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "arm64")
    assert "Detected architectures: arm64\n" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    assert has_line(action.repo_dir() / RELEASE, "Architectures: arm64")
    assert_package(packages_index(action, "arm64"), "testrepo-keyring")
    assert not (repo / "dists/testrepo/main/binary-amd64").exists()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_signed_appends_detected_architectures_to_an_existing_signed_config(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, f"{CONF}SignWith: {plain_fingerprint(gen_key)}\n")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "1.0", "arm64")
    output = action.run_repo(expect=0).output
    assert "Added arm64 to Architectures of testrepo" in output
    assert "title=SignWith" not in output
    repo = action.repo_dir()
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64 arm64")
    for arch in ("amd64", "arm64"):
        assert_package(packages_index(action, arch), "hello", "1.0")
        assert_package(packages_index(action, arch), "testrepo-keyring")
    action.verify_signature(repo, "testrepo", repo / "gpg.key")


# --- components -------------------------------------------------------------------------------------------------------


def test_appends_missing_component_to_an_existing_config(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", COMPONENTS="extra")
    write_conf(action, CONF)
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert has_line(repo / RELEASE, "Components: main extra")
    assert_package(repo / "dists/testrepo/extra/binary-amd64/Packages", "hello")


def test_multiple_components_declares_all_adds_packages_to_the_first(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", COMPONENTS="main contrib")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert has_line(repo / RELEASE, "Components: main contrib")
    assert_package(repo / AMD64, "hello")
    contrib = repo / "dists/testrepo/contrib/binary-amd64/Packages"
    assert contrib.is_file()
    refute_package(contrib, "hello")


def test_appends_a_missing_component_only_if_not_present_as_whole_word(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", COMPONENTS="main")
    write_conf(action, "Codename: testrepo\nComponents: mainline\nArchitectures: amd64\n")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert has_line(repo / RELEASE, "Components: mainline main")
    assert_package(repo / AMD64, "hello")


def test_github_output_contains_exactly_the_outputs_unsigned_custom_codename_and_components(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", CODENAME="noble", COMPONENTS="  main   contrib ")
    action.run_repo(expect=0)
    lines = action.github_output.read_text().splitlines()
    assert len(lines) == 5
    assert lines[0].startswith(f"dir={action.tmpdir}/")
    assert lines[1] == "keyring="
    assert lines[2] == "repo-name=testrepo"
    assert lines[3] == "codename=noble"
    # normalized whitespace, usable as is in a sources.list line
    assert lines[4] == "components=main contrib"


# --- packages ---------------------------------------------------------------------------------------------------------


def test_adds_a_package_found_multiple_times_only_once(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("hello", "1.0", "amd64", action.scan_dir / "a")
    action.make_deb("hello", "1.0", "amd64", action.scan_dir / "b")
    action.run_repo(expect=0)
    assert package_count(action.repo_dir() / AMD64, "hello") == 1


def test_keeps_multiple_versions_of_a_package(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "2.0", "amd64")
    action.run_repo(expect=0)
    packages = action.repo_dir() / AMD64
    assert_package(packages, "hello", "1.0")
    assert_package(packages, "hello", "2.0")


def test_cleans_up_db_entries_whose_pool_files_are_missing(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    old = action.tmp / "old"
    action.make_deb("gone", "1.0", "amd64", old)
    write_conf(action, CONF)
    state = action.scan_dir / ".repo/testrepo"
    action.run("reprepro", "-b", state, "includedeb", "testrepo", old / "gone_1.0_amd64.deb", expect=0)
    shutil.rmtree(state / "pool")

    action.make_deb("hello", "1.0", "amd64")
    assert "cleanup missing file gone_1.0_amd64.deb from repo" in action.run_repo(expect=0).output
    packages = action.repo_dir() / AMD64
    assert_package(packages, "hello")
    refute_package(packages, "gone")


def test_adds_packages_whose_file_names_contain_each_other(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    # the file name of libhello contains hello_1.0_amd64.deb, the order of both must not matter
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("libhello", "1.0", "amd64", action.scan_dir / "a")
    action.make_deb("libhello", "1.0", "amd64", action.scan_dir / "z")
    action.make_deb("hello", "1.0", "amd64", action.scan_dir / "zz")
    action.run_repo(expect=0)
    packages = action.repo_dir() / AMD64
    assert_package(packages, "libhello", "1.0")
    assert_package(packages, "hello", "1.0")


def test_adds_a_package_with_the_same_name_and_version_for_several_architectures(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", ARCHITECTURES="amd64 arm64")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("hello", "1.0", "arm64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert_package(repo / AMD64, "hello", "1.0")
    assert_package(repo / "dists/testrepo/main/binary-arm64/Packages", "hello", "1.0")


def test_limit_keeps_only_the_newest_versions(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", LIMIT="2")
    for version in ("1.0", "2.0", "3.0"):
        action.make_deb("hello", version, "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    refute_package_version(repo / AMD64, "hello", "1.0")
    assert_package(repo / AMD64, "hello", "2.0")
    assert_package(repo / AMD64, "hello", "3.0")
    assert not (repo / "pool/main/h/hello/hello_1.0_amd64.deb").exists()


def test_limit_drops_old_versions_from_an_existing_repo(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", LIMIT="1")
    v1 = action.tmp / "v1"
    action.make_deb("hello", "1.0", "amd64", v1)
    action.setenv(SCAN_DIR=str(v1))
    action.run_repo(expect=0)

    action.setenv(SCAN_DIR=str(action.scan_dir))
    action.reuse_state()
    action.make_deb("hello", "2.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    refute_package_version(repo / AMD64, "hello", "1.0")
    assert_package(repo / AMD64, "hello", "2.0")
    assert not (repo / "pool/main/h/hello/hello_1.0_amd64.deb").exists()


# --- override, section and priority -----------------------------------------------------------------------------------


def test_applies_an_override_file(action: Action) -> None:
    override = action.tmp / "override.testrepo"
    action.setenv(ALLOW_UNSIGNED="true", OVERRIDE=str(override))
    override.write_text("hello Priority extra\n")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    # "Priority: extra" within the 10 lines after "Package: hello"
    lines = (action.repo_dir() / AMD64).read_text().splitlines()
    starts = [i for i, line in enumerate(lines) if line == "Package: hello"]
    assert any("Priority: extra" in lines[i : i + 11] for i in starts)


def test_rejects_a_package_without_section_priority_when_no_fallback_is_set(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("bare", "1.0", "amd64", fields="")
    action.make_deb("hello", "1.0", "amd64")
    assert "No section given for 'bare'" in action.run_repo(expect="!").output


def test_section_priority_fill_missing_fields(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    action.make_deb("bare", "1.0", "amd64", fields="")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "bare", "Section") == "utils"
    assert stanza_field(packages, "bare", "Priority") == "extra"


def test_section_priority_only_fill_the_missing_field(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    action.make_deb("nosection", "1.0", "amd64", fields="Priority: important")
    action.make_deb("nopriority", "1.0", "amd64", fields="Section: games")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "nosection", "Section") == "utils"
    assert stanza_field(packages, "nosection", "Priority") == "important"
    assert stanza_field(packages, "nopriority", "Section") == "games"
    assert stanza_field(packages, "nopriority", "Priority") == "extra"


def test_section_priority_never_override_a_package_s_own_values(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "hello", "Section") == "misc"
    assert stanza_field(packages, "hello", "Priority") == "optional"


def test_includes_a_source_package_with_section_priority(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", ARCHITECTURES="amd64 source")
    action.make_dsc("srcpkg", "1.0")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    # reprepro exports Sources gzipped only
    sources = sources_index(action)
    assert sources.stat().st_size > 0
    assert stanza_field(sources, "srcpkg", "Section") == "utils"
    assert stanza_field(sources, "srcpkg", "Priority") == "extra"
    assert (repo / "pool/main/s/srcpkg/srcpkg_1.0.dsc").is_file()
    assert (repo / "pool/main/s/srcpkg/srcpkg_1.0.tar.gz").is_file()


def test_rejects_a_source_package_without_section_priority(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", ARCHITECTURES="amd64 source")
    action.make_dsc("srcpkg", "1.0")
    assert "No section and no priority for 'srcpkg'" in action.run_repo(expect="!").output


def test_section_priority_never_override_the_override_file(action: Action) -> None:
    override = action.tmp / "override.testrepo"
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", OVERRIDE=str(override))
    override.write_text("bare Section games\n")
    action.make_deb("bare", "1.0", "amd64", fields="")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "bare", "Section") == "games"
    # not set by the override file, so the input fills it
    assert stanza_field(packages, "bare", "Priority") == "extra"


def test_section_priority_respect_override_file_patterns_like_reprepro(action: Action) -> None:
    override = action.tmp / "override.testrepo"
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", OVERRIDE=str(override))
    # first matching pattern wins, explicit entries disable patterns for that package
    override.write_text("# comment\nb* Priority important\nba* Section games\nboth Section admin\n")
    action.make_deb("bare", "1.0", "amd64", fields="")
    action.make_deb("both", "1.0", "amd64", fields="")
    action.run_repo(expect=0)
    packages = packages_index(action)
    assert stanza_field(packages, "bare", "Section") == "utils"
    assert stanza_field(packages, "bare", "Priority") == "important"
    assert stanza_field(packages, "both", "Section") == "admin"
    assert stanza_field(packages, "both", "Priority") == "extra"


def test_section_priority_respect_an_override_file_of_an_existing_config(action: Action) -> None:
    assert_my_override_respected(
        action,
        "Codename: other\nComponents: main\nArchitectures: amd64\n\n"
        "Codename: testrepo\nComponents: main\nArchitectures: amd64\ndeboverride: my-override\n",
    )


def test_section_priority_respect_an_override_file_after_a_whitespace_only_line_like_reprepro(action: Action) -> None:
    assert_my_override_respected(
        action, "Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\nDebOverride: my-override\n"
    )


def test_section_priority_respect_an_override_file_with_comments_and_continuation_lines_like_reprepro(
    action: Action,
) -> None:
    assert_my_override_respected(
        action,
        "Codename:\n testrepo # c\nComponents: main\nArchitectures: amd64\nDebOverride: # c\n my-override # c\n",
    )


def test_section_priority_never_override_what_reprepro_finds_for_a_source_package(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", ARCHITECTURES="amd64 source")
    action.make_dsc("srcpkg", "1.0", fields="Section: games\nPriority: important")
    action.run_repo(expect=0)
    sources = sources_index(action)
    assert stanza_field(sources, "srcpkg", "Section") == "games"
    assert stanza_field(sources, "srcpkg", "Priority") == "important"


def test_section_priority_fill_fields_the_override_file_sets_with_wrong_case_reprepro_ignores_those(
    action: Action,
) -> None:
    override = action.tmp / "override.testrepo"
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", OVERRIDE=str(override))
    override.write_text("# section in a comment\nbare section games\nbare PRIORITY important\n")
    action.make_deb("bare", "1.0", "amd64", fields="")
    output = action.run_repo(expect=0).output
    packages = packages_index(action)
    assert stanza_field(packages, "bare", "Section") == "utils"
    assert stanza_field(packages, "bare", "Priority") == "extra"
    # likely typos are reported
    assert matches_glob(output, "::warning title=Override field ignored::", "2: bare section games")
    assert matches_glob(output, "::warning title=Override field ignored::", "3: bare PRIORITY important")
    assert "1: # section" not in output


def test_section_priority_respect_override_files_referenced_with_b_o_c_and(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    state = action.scan_dir / ".repo/testrepo"
    for sub in ("conf/distributions", "overrides", "conf/ov", "outdir-ov"):
        (state / sub).mkdir(parents=True)
    (action.scan_dir / "ovwd").mkdir()
    prefixes = {
        "one": "+b/overrides",
        "two": "+c/ov",
        "four": "+o/outdir-ov",
        # relative to the working directory, which is scan-dir here
        "five": "./ovwd",
    }
    # ~/ only with a native reprepro: the containerized one has its own home,
    # and a changed HOME would move the rootless podman image store into the test dir
    if which("reprepro") != str(action.tmp / "bin" / "reprepro"):
        home = action.tmp / "home"
        action.setenv(HOME=str(home))
        home.mkdir()
        prefixes["three"] = "~"
    for codename, prefix in prefixes.items():
        (state / f"conf/distributions/{codename}.conf").write_text(
            f"Codename: {codename}\nComponents: main\nArchitectures: amd64\nDebOverride: {prefix}/override.{codename}\n"
        )
    override = "bare Section games\nbare Priority important\n"
    for path in (
        state / "overrides/override.one",
        state / "conf/ov/override.two",
        state / "outdir-ov/override.four",
        action.scan_dir / "ovwd/override.five",
    ):
        path.write_text(override)
    if "three" in prefixes:
        (action.tmp / "home/override.three").write_text(override)
    action.make_deb("bare", "1.0", "amd64", fields="")
    for codename in prefixes:
        action.setenv(CODENAME=codename)
        action.github_output.write_text("")
        action.run_repo(expect=0)
        packages = packages_index(action, codename=codename)
        assert stanza_field(packages, "bare", "Section") == "games", codename
        assert stanza_field(packages, "bare", "Priority") == "important", codename


def test_section_priority_only_fill_the_field_reprepro_misses_for_a_source_package(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", ARCHITECTURES="amd64 source")
    action.make_dsc("srcpkg", "1.0", fields="Section: games")
    action.run_repo(expect=0)
    sources = sources_index(action)
    assert stanza_field(sources, "srcpkg", "Section") == "games"
    assert stanza_field(sources, "srcpkg", "Priority") == "extra"


def test_section_priority_never_override_a_dscoverride_file(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra")
    write_conf(action, "Codename: testrepo\nComponents: main\nArchitectures: amd64 source\nDscOverride: dsc-override\n")
    (conf_dir(action) / "dsc-override").write_text("srcpkg Section admin\nsrcpkg Priority important\n")
    action.make_dsc("srcpkg", "1.0")
    action.run_repo(expect=0)
    sources = sources_index(action)
    assert stanza_field(sources, "srcpkg", "Section") == "admin"
    assert stanza_field(sources, "srcpkg", "Priority") == "important"


# --- changed packages -------------------------------------------------------------------------------------------------


def test_skips_packages_already_present_in_an_existing_repo_db_warns_if_they_changed(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    original = changed_package_in_db(action)
    output = action.run_repo(expect=0).output
    assert any("OK" in line for line in output.splitlines() if "Checking for package hello 1.0 (amd64)" in line)
    assert "Adding" not in output
    assert f"::warning {CHANGED_MESSAGE}" in output
    assert sha256(action.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb") == original


def test_no_warning_for_an_unchanged_package_already_present_in_an_existing_repo_db(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, CONF)
    deb = action.make_deb("hello", "1.0", "amd64")
    action.run("reprepro", "-b", action.scan_dir / ".repo/testrepo", "includedeb", "testrepo", deb, expect=0)
    assert "Package not replaced" not in action.run_repo(expect=0).output


def test_fail_on_changed_package_fails_for_a_changed_package_in_an_existing_repo_db(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", FAIL_ON_CHANGED_PACKAGE="true")
    changed_package_in_db(action)
    output = action.run_repo(expect=1).output
    assert f"::error {CHANGED_MESSAGE}" in output
    assert "::error title=Changed packages::1 package(s) differ" in output
    assert action.gh_output("dir") == ""


def test_fail_on_changed_package_fails_for_a_changed_duplicate_in_scan_dir(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", FAIL_ON_CHANGED_PACKAGE="TRUE")
    action.make_deb("hello", "1.0", "amd64", action.scan_dir / "a")
    action.rebuild_changed_deb("hello", "1.0", "amd64", action.scan_dir / "b/hello_1.0_amd64.deb")
    assert "::error title=Changed packages::" in action.run_repo(expect=1).output


def test_fail_on_changed_package_keeps_working_for_identical_duplicates_and_keyring_metadata_changes(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key), FAIL_ON_CHANGED_PACKAGE="true")
    deb = action.make_deb("hello", "1.0", "amd64", action.scan_dir / "a")
    shutil.copyfile(deb, action.tmp / "hello.deb")
    (action.scan_dir / "b").mkdir()
    shutil.copyfile(action.tmp / "hello.deb", action.scan_dir / "b/hello_1.0_amd64.deb")
    run_signed(action)
    same_version_keyring(action, gen_key, "metadata")
    output = run_signed(action)[0].output
    assert "::notice title=Keyring package kept::" in output
    assert "Changed packages" not in output


def test_skips_a_source_package_already_present_in_an_existing_repo_db(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true", SECTION="utils", PRIORITY="extra", ARCHITECTURES="amd64 source")
    action.make_dsc("srcpkg", "1.0")
    action.run_repo(expect=0)
    action.reuse_state()
    output = action.run_repo(expect=0).output
    checks = [line for line in output.split("\n") if "Checking for package srcpkg 1.0 (source)" in line]
    assert any("OK" in line for line in checks)
    assert "Adding" not in output
    assert "Package not replaced" not in output


# --- outputs ----------------------------------------------------------------------------------------------------------


def test_output_dir_is_world_readable(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    paths = [repo, *repo.rglob("*")]
    assert [p for p in paths if not p.lstat().st_mode & stat.S_IROTH] == []
    dirs = [p for p in paths if p.is_dir() and not p.is_symlink()]
    assert [p for p in dirs if not p.lstat().st_mode & stat.S_IXOTH] == []


def test_github_output_contains_exactly_the_outputs_signed_defaults(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.run_repo(expect=0)
    lines = action.github_output.read_text().splitlines()
    assert len(lines) == 5
    assert lines[0].startswith(f"dir={action.tmpdir}/")
    assert lines[1:] == ["keyring=testrepo-keyring", "repo-name=testrepo", "codename=testrepo", "components=main"]


def test_readme_summary_step_renders_the_apt_setup_from_the_outputs_signed(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key), CODENAME="noble", COMPONENTS="main contrib")
    action.run_repo(expect=0)
    output = readme_summary(action, "https://example.invalid/repo")
    assert "sudo curl -sfLo /etc/apt/trusted.gpg.d/testrepo-keyring.asc https://example.invalid/repo/gpg.key" in output
    assert (
        'echo "deb https://example.invalid/repo/ noble main contrib" | sudo tee /etc/apt/sources.list.d/testrepo.list'
        in output
    )
    assert (
        "sudo apt-get update && sudo apt-get install testrepo-keyring && "
        "sudo rm /etc/apt/trusted.gpg.d/testrepo-keyring.asc" in output
    )
    assert "trusted=yes" not in output


def test_readme_summary_step_renders_the_apt_setup_from_the_outputs_unsigned(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.run_repo(expect=0)
    output = readme_summary(action, "https://example.invalid/repo/")
    assert (
        'echo "deb [trusted=yes] https://example.invalid/repo/ testrepo main" | '
        "sudo tee /etc/apt/sources.list.d/testrepo.list" in output
    )
    assert "gpg.key" not in output


def test_output_dir_only_contains_dists_pool_and_gpg_key(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.run_repo(expect=0)
    assert sorted(p.name for p in action.repo_dir().iterdir()) == ["dists", "gpg.key", "pool"]
