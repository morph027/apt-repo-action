"""End-to-end: consume the generated repos with a real apt client."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from .helpers import Action, KeyGen, deb_field, files_equal, gpg, run, version_gt


@pytest.fixture
def apt(action: Action) -> Action:
    """The action environment with hello 1.0 (amd64) in the scan dir."""
    action.make_deb("hello", "1.0", "amd64")
    return action


def build_and_serve(action: Action) -> int:
    action.run_repo(expect=0)
    return action.serve_dir(action.repo_dir())


def signed_repo(action: Action, gen_key: KeyGen) -> int:
    action.setenv(SIGNING_KEY=gen_key("plain"))
    return build_and_serve(action)


def unsigned_repo(action: Action) -> int:
    action.setenv(ALLOW_UNSIGNED="true")
    return build_and_serve(action)


def sources(port: int, options: str = "") -> str:
    return f"deb {options}http://127.0.0.1:{port}/ testrepo main"


def trust_gpg_key(action: Action) -> None:
    assert action.apt_root
    shutil.copy(action.repo_dir() / "gpg.key", action.apt_root / "etc/apt/trusted.gpg.d/testrepo.asc")


def assert_downloads_hello(action: Action) -> None:
    action.apt_client("download", "hello", expect=0)
    assert action.apt_root
    assert (action.apt_root / "download/hello_1.0_amd64.deb").is_file()


def test_apt_signed_repo_with_gpg_key_as_trusted_key(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    apt.apt_setup(sources(port))
    trust_gpg_key(apt)
    apt.apt_client("update", expect=0)
    assert_downloads_hello(apt)


def test_apt_signed_repo_with_the_keyring_package_installed(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    root = apt.apt_setup(sources(port))
    # "install" the keyring package into the private root
    (deb,) = (apt.repo_dir() / "pool").rglob("testrepo-keyring_*_all.deb")
    run("dpkg-deb", "-x", deb, root, expect=0)
    assert list((root / "etc/apt/trusted.gpg.d").rglob("testrepo-keyring-*.gpg"))
    apt.apt_client("update", expect=0)
    assert_downloads_hello(apt)
    # keyring package itself is installable from the repo
    apt.apt_client("download", "testrepo-keyring", expect=0)


def test_apt_signed_repo_with_signed_by(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    # apt needs a .asc/.gpg extension to detect the key format
    key = apt.tmp / "apt/keys/testrepo.asc"
    key.parent.mkdir(parents=True)
    shutil.copy(apt.repo_dir() / "gpg.key", key)
    apt.apt_setup(sources(port, f"[signed-by={key}] "))
    apt.apt_client("update", expect=0)
    assert_downloads_hello(apt)


def test_apt_signed_repo_without_the_key_is_rejected(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    apt.apt_setup(sources(port))
    output = apt.apt_client("update", expect="!").output
    assert "NO_PUBKEY" in output or "is not signed" in output or "Missing key" in output


def test_apt_signed_repo_with_a_different_key_is_rejected(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    root = apt.apt_setup(sources(port))
    gen_key("other")
    (root / "etc/apt/trusted.gpg.d/other.asc").write_bytes(gpg(gen_key.home("other"), "--export", "--armor"))
    apt.apt_client("update", expect="!")


def test_apt_unsigned_repo_with_trusted_yes(apt: Action) -> None:
    port = unsigned_repo(apt)
    apt.apt_setup(sources(port, "[trusted=yes] "))
    apt.apt_client("update", expect=0)
    assert_downloads_hello(apt)


def test_apt_unsigned_repo_without_trusted_yes_is_rejected(apt: Action) -> None:
    port = unsigned_repo(apt)
    apt.apt_setup(sources(port))
    assert "is not signed" in apt.apt_client("update", expect="!").output


def test_apt_tampered_package_is_rejected(apt: Action, gen_key: KeyGen) -> None:
    port = signed_repo(apt, gen_key)
    root = apt.apt_setup(sources(port))
    trust_gpg_key(apt)
    apt.apt_client("update", expect=0)
    # replace the package with a different build of the same name and version
    tampered = apt.rebuild_changed_deb("hello", "1.0", "amd64", apt.tmp / "tampered.deb", line="tampered")
    pool_deb = apt.repo_dir() / "pool/main/h/hello/hello_1.0_amd64.deb"
    assert not files_equal(tampered, pool_deb)
    shutil.copyfile(tampered, pool_deb)
    output = apt.apt_client("download", "hello", expect="!").output
    assert "Hash Sum mismatch" in output or "unexpected size" in output
    assert not (root / "download/hello_1.0_amd64.deb").exists()


# --- key rotation --------------------------------------------------------------


def rotation_phase(action: Action, phase: int, *keys: str) -> str:
    """Build and serve the next state of the repo, returns the bin/repo.sh output. Keeps the trusted keys of the
    client, only points it to the new server."""
    action.setenv(SIGNING_KEY=action.dated_keys(*keys))
    if phase > 1:
        action.reuse_state()
    action.github_output.write_text("")
    output = action.run_repo(expect=0).output
    action.stop_server()
    port = action.serve_dir(action.repo_dir())
    action.apt_setup(sources(port))
    return output


def install_keyring(action: Action) -> str:
    """Install or upgrade the keyring package like dpkg does (remove the files of the installed version, unpack the
    new one), returns its version."""
    root = action.apt_root
    assert root
    for old in (root / "download").glob("*.deb"):
        old.unlink()
    action.apt_client("download", "testrepo-keyring", expect=0)
    (deb,) = (root / "download").rglob("testrepo-keyring_*.deb")
    keyring_list = root / "keyring.list"
    if keyring_list.is_file():
        for file in keyring_list.read_text().splitlines():
            (root / file).unlink(missing_ok=True)
    run("dpkg-deb", "-x", deb, root, expect=0)
    members = run("sh", "-c", 'dpkg-deb --fsys-tarfile "$1" | tar -t', "sh", deb, expect=0).output.splitlines()
    keyring_list.write_text("".join(f"{m}\n" for m in members if m.endswith(".gpg")))
    return deb_field(deb, "Version")


def trusted_keys(root: Path) -> str:
    return " ".join(sorted(p.name for p in (root / "etc/apt/trusted.gpg.d").rglob("*") if p.is_file()))


def test_apt_key_rotation_with_a_transition_period(apt: Action) -> None:
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    apt.dated_gpg("one", 1577836800, "--quick-gen-key", "One <one@example.invalid>", "ed25519", "sign", "20y")
    apt.dated_gpg("two", 1609459200, "--quick-gen-key", "Two <two@example.invalid>", "ed25519", "sign", "20y")

    # 1. key 1 only: bootstrap with gpg.key, then switch to the keyring package
    rotation_phase(apt, 1, "one")
    root = apt.apt_root
    assert root
    bootstrap = root / "etc/apt/trusted.gpg.d/bootstrap.asc"
    shutil.copy(apt.repo_dir() / "gpg.key", bootstrap)
    apt.apt_client("update", expect=0)
    v1 = install_keyring(apt)
    bootstrap.unlink()
    assert trusted_keys(root) == "testrepo-keyring-1577836800.gpg"
    # a client that never upgrades its keyring package
    stale = apt.tmp / "apt-stale"
    shutil.copytree(root, stale, symlinks=True)

    # 2. transition: both keys sign, clients trusting only key 1 still work and get key 2
    rotation_phase(apt, 2, "one", "two")
    apt.apt_client("update", expect=0)
    v2 = install_keyring(apt)
    assert trusted_keys(root) == "testrepo-keyring-1577836800.gpg testrepo-keyring-1609459200.gpg"
    assert version_gt(v2, v1)
    assert_downloads_hello(apt)

    # 3. key 1 removed: higher keyring version although no key material is newer, key 1 is dropped
    phase_output = rotation_phase(apt, 3, "two")
    assert "::notice title=Keyring version bumped::" in phase_output
    apt.apt_client("update", expect=0)
    v3 = install_keyring(apt)
    assert trusted_keys(root) == "testrepo-keyring-1609459200.gpg"
    assert version_gt(v3, v2)
    for old in (root / "download").glob("*.deb"):
        old.unlink()
    assert_downloads_hello(apt)

    # clients that skipped the transition period only trust key 1 and are locked out
    current = (root / "etc/apt/sources.list").read_text()
    apt.apt_root = stale
    (stale / "etc/apt/sources.list").write_text(current)
    output = apt.apt_client("update", expect="!").output
    assert f"NO_PUBKEY {apt.dated_key('two', 'fingerprint')[-16:]}" in output
