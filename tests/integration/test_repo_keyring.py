"""bin/repo.sh: the keyring package - contents, metadata, published packages and keyring versions/epochs."""

from __future__ import annotations

import re
import shutil

from .helpers import (
    Action,
    KeyGen,
    assert_package,
    built_keyrings,
    deb_field,
    files_equal,
    package_count,
    refute_package,
    run,
    sha256,
    version_gt,
)
from .repo_helpers import (
    AMD64,
    matches_glob,
    packages_index,
    plain_key,
    pool_keyring,
    published_keyring_version,
    rebuild_with_version,
    rotate_to_newer_key,
    same_version_keyring,
    signed,
    stanza_field,
)

OUR_FORMAT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{6}"


# --- keyring package --------------------------------------------------------------------------------------------------


def test_unsigned_repo_skips_a_keyring_package_found_in_scan_dir(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("hello", "1.0", "amd64")
    action.make_deb("testrepo-keyring", "1.0", "all")
    output = action.run_repo(expect=0).output
    assert "Skipping keyring package testrepo-keyring_1.0_all.deb" in output
    packages = action.repo_dir() / AMD64
    assert_package(packages, "hello")
    refute_package(packages, "testrepo-keyring")


def test_keyring_package_contains_the_public_key_and_verifies_the_repo(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.run_repo(expect=0)

    repo = action.repo_dir()
    (deb,) = (repo / "pool").rglob("testrepo-keyring_*_all.deb")
    assert deb.is_file()
    assert deb_field(deb, "Package") == "testrepo-keyring"
    assert re.fullmatch(r"1:[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{6}", deb_field(deb, "Version"))
    assert deb_field(deb, "Maintainer") == "apt-repo-action@test-owner"
    assert deb_field(deb, "Homepage") == "https://github.com/test-owner/test-repo"

    keyring = action.tmp / "keyring"
    run("dpkg-deb", "-x", deb, keyring, expect=0)
    keys = list((keyring / "etc/apt/trusted.gpg.d").rglob("testrepo-keyring-*.gpg"))
    assert len(keys) == 1
    action.verify_signature(repo, "testrepo", keys[0])


def test_keyring_package_is_reproducible(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    checksums = []
    for n in (1, 2):
        scan = action.tmp / f"scan-{n}"
        scan.mkdir(parents=True)
        action.setenv(SCAN_DIR=str(scan))
        action.run_repo(expect=0, cwd=scan)
        checksums.append([sha256(p) for p in (action.repo_dir() / "pool").rglob("testrepo-keyring_*.deb")])
    assert checksums[0]
    assert checksums[0] == checksums[1]


def test_custom_keyring_name_maintainer_and_homepage(action: Action, gen_key: KeyGen) -> None:
    action.setenv(
        SIGNING_KEY=plain_key(gen_key),
        KEYRING_NAME="custom",
        MAINTAINER="Jane <jane@example.invalid>",
        HOMEPAGE="https://example.invalid",
    )
    action.run_repo(expect=0)
    assert action.gh_output("keyring") == "custom-keyring"
    (deb,) = (action.repo_dir() / "pool").rglob("custom-keyring_*_all.deb")
    assert deb_field(deb, "Maintainer") == "Jane <jane@example.invalid>"
    assert deb_field(deb, "Homepage") == "https://example.invalid"


def test_removes_the_keyring_package_from_an_existing_signed_repo_db_when_unsigned(
    action: Action, gen_key: KeyGen
) -> None:
    # first run: signed repo, keep its reprepro state as .repo for the second run
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    (state,) = (p for p in action.tmpdir.glob("*/.repo") if p.is_dir())
    assert (state / "testrepo/db").is_dir()

    scan = action.tmp / "scan-2"
    action.setenv(SIGNING_KEY="", ALLOW_UNSIGNED="true", SCAN_DIR=str(scan))
    scan.mkdir()
    run("cp", "-R", state, f"{scan}/", expect=0)
    action.github_output.write_text("")
    output = action.run_repo(expect=0, cwd=scan).output
    assert "::warning title=Keyring package removed::" in output
    repo = action.repo_dir()
    assert_package(repo / AMD64, "hello")
    refute_package(repo / AMD64, "testrepo-keyring")
    assert not (repo / "dists/testrepo/InRelease").exists()


def test_includes_the_keyring_package_with_a_scan_dir_different_from_the_working_directory(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    cwd = action.tmp / "cwd"
    cwd.mkdir()
    action.run_repo(expect=0, cwd=cwd)
    packages = action.repo_dir() / AMD64
    assert_package(packages, "hello")
    assert_package(packages, "testrepo-keyring")
    # nothing written to the working directory
    assert not list(cwd.iterdir())


def test_keyring_package_defaults_to_section_misc_and_priority_optional(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.run_repo(expect=0)
    deb = pool_keyring(action)
    assert deb_field(deb, "Section") == "misc"
    assert deb_field(deb, "Priority") == "optional"
    assert stanza_field(packages_index(action), "testrepo-keyring", "Section") == "misc"


def test_keyring_package_uses_section_priority(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key), SECTION="admin", PRIORITY="important")
    action.run_repo(expect=0)
    deb = pool_keyring(action)
    assert deb_field(deb, "Section") == "admin"
    assert deb_field(deb, "Priority") == "important"


def test_warns_if_packages_were_imported_but_no_keyring_package(action: Action, gen_key: KeyGen) -> None:
    import_dir = action.tmp / "import"
    action.setenv(SIGNING_KEY=plain_key(gen_key), IMPORT_DIR=str(import_dir))
    action.make_deb("old", "1.0", "amd64", import_dir)
    result, _ = signed(action)
    assert "::warning title=Published keyring package not imported::" in result.output
    assert_package(packages_index(action), "old")


def test_keyring_metadata_changes_with_an_existing_reprepro_state_are_no_changed_package(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key), FAIL_ON_CHANGED_PACKAGE="true")
    signed(action)
    action.reuse_state()
    action.setenv(MAINTAINER="Someone Else <else@example.invalid>")
    result, _ = signed(action)
    assert "::notice title=Keyring package kept::" in result.output
    assert "Package not replaced" not in result.output
    assert "Changed packages" not in result.output


# --- keyring version --------------------------------------------------------------------------------------------------


def test_keyring_version_follows_key_updates_new_expiry_date_new_subkey(action: Action) -> None:
    # 2020-01-01 00:00:00, 2021-06-01 12:00:00, 2022-03-01 08:09:10 UTC
    action.dated_gpg("key", 1577836800, "--quick-gen-key", "Dated <dated@example.invalid>", "ed25519", "sign", "20y")
    fpr = action.dated_key("key", "fingerprint")
    versions = []
    for step in ("initial", "expiry", "subkey"):
        if step == "expiry":
            action.dated_gpg("key", 1622548800, "--quick-set-expire", fpr, "0")
        elif step == "subkey":
            action.dated_gpg("key", 1646122150, "--quick-add-key", fpr, "ed25519", "sign", "0")
        action.setenv(SIGNING_KEY=action.dated_key("key", "export-secret-keys"))
        _, keyring_deb = signed(action)
        action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")
        versions.append(deb_field(keyring_deb, "Version"))
        # the keyring package ships the current key material, under a stable file name
        extracted = action.tmp / f"keyring-{step}"
        run("dpkg-deb", "-x", keyring_deb, extracted, expect=0)
        shipped = extracted / "etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg"
        assert shipped.read_bytes() == action.dated_public_key("key"), step
    assert versions[0] == "1:2020-01-01.000000"
    assert versions[1] == "1:2021-06-01.120000"
    assert versions[2] == "1:2022-03-01.080910"
    assert version_gt(versions[1], "1:2020-01-01")


def test_keeps_a_published_keyring_package_differing_only_in_metadata_with_a_notice(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published = same_version_keyring(action, gen_key, "metadata")
    result, keyring_deb = signed(action)
    assert "::notice title=Keyring package kept::" in result.output
    assert "Package not replaced" not in result.output
    assert files_equal(published, keyring_deb)


def test_bumps_the_keyring_version_if_the_published_one_has_different_keys_at_the_same_version(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published_version = deb_field(same_version_keyring(action, gen_key, "keys"), "Version")
    result, keyring_deb = signed(action)
    assert "::notice title=Keyring version bumped::" in result.output
    assert "Package not replaced" not in result.output
    rebuilt_version = deb_field(keyring_deb, "Version")
    assert version_gt(rebuilt_version, published_version)
    packages = packages_index(action)
    assert_package(packages, "testrepo-keyring", published_version)
    assert_package(packages, "testrepo-keyring", rebuilt_version)


def test_keeps_the_published_keyring_version_if_the_keys_are_unchanged(action: Action, gen_key: KeyGen) -> None:
    # e.g. a repo published with the former date-only versions: no new keyring package just for the scheme
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    deb = same_version_keyring(action, gen_key, "metadata")
    rebuild_with_version(
        action, deb, action.tmp / "old-scheme", "1:2020-01-01", deb.parent / "testrepo-keyring_2020-01-01_all.deb"
    )
    result, _ = signed(action)
    assert "Keyring version bumped" not in result.output
    packages = packages_index(action)
    assert package_count(packages, "testrepo-keyring") == 1
    assert_package(packages, "testrepo-keyring", "1:2020-01-01")


def test_does_not_bump_the_keyring_version_again_on_a_rerun(action: Action) -> None:
    bumped_version = rotate_to_newer_key(action)
    action.reuse_state()
    result, _ = signed(action)
    assert "Keyring version bumped" not in result.output
    packages = packages_index(action)
    assert package_count(packages, "testrepo-keyring") == 2
    assert_package(packages, "testrepo-keyring", bumped_version)


def test_limit_1_keeps_only_the_bumped_keyring_version(action: Action) -> None:
    action.setenv(LIMIT="1")
    bumped_version = rotate_to_newer_key(action)
    packages = packages_index(action)
    assert package_count(packages, "testrepo-keyring") == 1
    assert_package(packages, "testrepo-keyring", bumped_version)


def test_bumps_the_keyring_version_above_a_published_date_only_version(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    deb = same_version_keyring(action, gen_key, "keys")
    rebuild_with_version(
        action, deb, action.tmp / "date-only", "1:2030-01-01", deb.parent / "testrepo-keyring_2030-01-01_all.deb"
    )
    _, keyring_deb = signed(action)
    assert deb_field(keyring_deb, "Version") == "1:2030-01-01.000001"


def test_keys_created_in_the_same_second_get_separate_keyring_files(action: Action) -> None:
    action.dated_gpg("first", 1577836800, "--quick-gen-key", "First <first@example.invalid>", "ed25519", "sign", "20y")
    action.dated_gpg(
        "second", 1577836800, "--quick-gen-key", "Second <second@example.invalid>", "ed25519", "sign", "20y"
    )
    action.setenv(SIGNING_KEY=action.dated_keys("first", "second"))
    _, keyring_deb = signed(action)
    contents = run("dpkg-deb", "-c", keyring_deb, expect=0).output
    files = sorted(re.findall(r"testrepo-keyring-[^ ]*\.gpg$", contents, re.M))
    assert len(files) == 2
    assert "testrepo-keyring-1577836800.gpg" in files
    assert any(re.fullmatch(r"testrepo-keyring-1577836800-[0-9A-F]{16}\.gpg", f) for f in files)


# --- keyring epochs ---------------------------------------------------------------------------------------------------


def test_raises_the_keyring_epoch_above_a_published_version_in_another_format(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    # sorts above any epoch 2 version in our format
    published_keyring_version(action, gen_key, "keys", "2:9999")
    result, keyring_deb = signed(action)
    assert "::notice title=Keyring epoch raised::" in result.output
    version = deb_field(keyring_deb, "Version")
    assert re.fullmatch(rf"3:{OUR_FORMAT}", version), version
    assert version_gt(version, "2:9999")


def test_stays_in_a_higher_published_epoch_if_that_is_enough(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published_keyring_version(action, gen_key, "keys", "2:1")
    result, keyring_deb = signed(action)
    assert "Keyring epoch raised" not in result.output
    version = deb_field(keyring_deb, "Version")
    assert re.fullmatch(rf"2:{OUR_FORMAT}", version), version
    assert version_gt(version, "2:1")


def test_bumps_within_a_higher_published_epoch_in_our_format(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published_keyring_version(action, gen_key, "keys", "3:2099-01-01.000000")
    _, keyring_deb = signed(action)
    assert deb_field(keyring_deb, "Version") == "3:2099-01-01.000001"


def test_keeps_a_higher_published_epoch_if_the_keys_are_unchanged(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published_keyring_version(action, gen_key, "metadata", "3:2030-01-01")
    result, _ = signed(action)
    assert "Keyring version bumped" not in result.output
    assert "Keyring epoch raised" not in result.output
    packages = packages_index(action)
    assert package_count(packages, "testrepo-keyring") == 1
    assert_package(packages, "testrepo-keyring", "3:2030-01-01")


def test_avoids_a_keyring_version_used_in_another_epoch_pool_file_names_have_no_epoch(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    built = built_keyrings(action.tmpdir)[0]
    built_version = deb_field(built, "Version")
    # same keys, but a higher version in another format, next to the former 1:<version>
    published = published_keyring_version(action, gen_key, "metadata", "2:9999")
    shutil.copy(built, published.parent)
    result, keyring_deb = signed(action)
    version = deb_field(keyring_deb, "Version")
    assert version.startswith("3:")
    assert version.removeprefix("3:") != built_version.removeprefix("1:")
    assert version_gt(version, "2:9999")
    # the notice shows the version actually built
    assert matches_glob(result.output, "::notice title=Keyring epoch raised::", f", using {version}.")


def test_a_published_epoch_0_keyring_with_the_computed_version_gets_a_new_epoch_1_version_and_pool_file(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    built_version = deb_field(built_keyrings(action.tmpdir)[0], "Version").removeprefix("1:")
    published_keyring_version(action, gen_key, "metadata", f"0:{built_version}")
    _, keyring_deb = signed(action)
    version = deb_field(keyring_deb, "Version")
    assert version.startswith("1:")
    assert version.removeprefix("1:") != built_version
    assert version_gt(version, built_version)


def test_treats_a_published_keyring_version_with_an_impossible_date_as_another_format(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    # same keys: the published version would be kept, which needs its time
    published_keyring_version(action, gen_key, "metadata", "1:2021-02-30")
    _, keyring_deb = signed(action)
    assert version_gt(deb_field(keyring_deb, "Version"), "1:2021-02-30")


def test_does_not_keep_a_published_keyring_version_in_epoch_0(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    signed(action)
    published_keyring_version(action, gen_key, "metadata", "0:2020-01-01")
    _, keyring_deb = signed(action)
    version = deb_field(keyring_deb, "Version")
    assert version.startswith("1:")
    assert version_gt(version, "0:2020-01-01")
