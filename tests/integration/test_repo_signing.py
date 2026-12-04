"""bin/repo.sh: signing - signing-key validation, unsigned repos, keys and passphrases, the gnupg home and
SignWith handling of existing configs."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .helpers import (
    TIMEOUT,
    Action,
    KeyGen,
    assert_package,
    deb_field,
    files_equal,
    gpg,
    has_line,
    run,
    sha256,
)
from .repo_helpers import (
    AMD64,
    CONF,
    PROTECTED_PASSPHRASE,
    RELEASE,
    gnupg_socketdir,
    multiline_signwith_config,
    plain_fingerprint,
    plain_key,
    pool_keyring,
    protected_key,
    signed,
    socketdir_root,
    write_conf,
)


def state_confs(action: Action) -> list[Path]:
    """``<TMPDIR>/tmp.*/.repo/testrepo/conf/distributions`` of the runs."""
    return sorted(action.tmpdir.glob("tmp.*/.repo/testrepo/conf/distributions"))


def gpgv_validsig(keyring: Path, fingerprint: str, *files: Path) -> bool:
    """gpgv reports a valid signature (VALIDSIG status) of ``fingerprint`` on ``files``."""
    proc = subprocess.run(
        ["gpgv", "--keyring", keyring, "--status-fd", "1", *files],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=TIMEOUT,
        check=False,
    )
    return re.search(rf"^\[GNUPG:\] VALIDSIG {fingerprint} ", proc.stdout.decode(), re.M) is not None


def list_sigs_digest() -> str:
    """SHA256 of ``gpg --with-colons --list-sigs`` on the test's GNUPGHOME."""
    return sha256(gpg(None, "--with-colons", "--list-sigs", check=False))


def year_ago() -> int:
    """Epoch of one year ago."""
    return int(time.time()) - 365 * 86400


# --- input validation -------------------------------------------------------------------------------------------------


def test_fails_without_signing_key_unless_allow_unsigned_is_set(action: Action) -> None:
    action.make_deb("hello", "1.0", "amd64")
    output = action.run_repo(expect=1).output
    assert "::error title=Missing signing-key::signing-key is empty" in output
    assert action.gh_output("dir") == ""


def test_fails_with_signing_key_passphrase_but_without_signing_key(action: Action) -> None:
    action.setenv(SIGNING_KEY_PASSPHRASE="foo", ALLOW_UNSIGNED="true")
    output = action.run_repo(expect=1).output
    assert "signing-key-passphrase is set but signing-key is empty" in output


def test_fails_with_an_invalid_signing_key(action: Action) -> None:
    action.setenv(SIGNING_KEY="this is not a key")
    assert "::error title=Invalid signing-key::" in action.run_repo(expect=1).output


# --- unsigned ---------------------------------------------------------------------------------------------------------


def test_creates_an_unsigned_repo_with_allow_unsigned(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    action.make_deb("hello", "1.0", "amd64")
    output = action.run_repo(expect=0).output
    assert "::warning title=Unsigned repository::" in output

    repo = action.repo_dir()
    assert repo.is_dir()
    assert (repo / RELEASE).is_file()
    assert not (repo / "dists/testrepo/InRelease").exists()
    assert not (repo / "dists/testrepo/Release.gpg").exists()
    assert not (repo / "gpg.key").exists()
    assert_package(repo / AMD64, "hello", "1.0")
    assert (repo / "pool/main/h/hello/hello_1.0_amd64.deb").is_file()
    # no keyring package for unsigned repos
    assert not (repo / "pool/main/t/testrepo-keyring").is_dir()
    assert has_line(action.github_output, "keyring=")


def test_allow_unsigned_is_case_insensitive(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="TRUE")
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)


# --- signing keys and passphrases -------------------------------------------------------------------------------------


def test_creates_a_signed_repo_with_an_unprotected_key(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)

    repo = action.repo_dir()
    assert (repo / "gpg.key").is_file()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    assert_package(repo / AMD64, "hello", "1.0")
    assert_package(repo / AMD64, "testrepo-keyring")
    assert action.gh_output("keyring") == "testrepo-keyring"


def test_creates_a_signed_repo_with_a_passphrase_protected_key(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=protected_key(gen_key), SIGNING_KEY_PASSPHRASE=PROTECTED_PASSPHRASE)
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)

    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    assert_package(repo / AMD64, "hello", "1.0")


def test_never_passes_the_passphrase_as_command_line_argument(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=protected_key(gen_key), SIGNING_KEY_PASSPHRASE=PROTECTED_PASSPHRASE)
    # shim gpgconf, so bin/repo.sh runs a logging gpg-preset-passphrase wrapper
    shim = action.tmp / "shim"
    real_gpgconf = shutil.which("gpgconf", path=os.environ["PATH"])
    real_libexec = run("gpgconf", "--list-dirs", "libexecdir", expect=0).output.strip()
    (shim / "bin").mkdir(parents=True)
    (shim / "libexec").mkdir()
    gpgconf = shim / "bin/gpgconf"
    gpgconf.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == "--list-dirs libexecdir" ]]; then\n'
        f'    echo "{shim}/libexec"\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{real_gpgconf}" "$@"\n'
    )
    preset = shim / "libexec/gpg-preset-passphrase"
    preset.write_text(
        f'#!/bin/bash\nprintf \'%s\\n\' "$@" >>"{shim}/args.log"\nexec "{real_libexec}/gpg-preset-passphrase" "$@"\n'
    )
    gpgconf.chmod(0o755)
    preset.chmod(0o755)
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0, PATH=f"{shim}/bin{os.pathsep}{os.environ['PATH']}")

    # the wrapper was used, the passphrase still worked, but never showed up in the arguments
    args_log = shim / "args.log"
    assert args_log.stat().st_size > 0
    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    logged = args_log.read_text()
    assert PROTECTED_PASSPHRASE not in logged
    assert "s3cr3t" not in logged


def test_fails_with_a_passphrase_protected_key_but_no_passphrase(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=protected_key(gen_key))
    action.make_deb("hello", "1.0", "amd64")
    assert "Could not finish exporting 'testrepo'" in action.run_repo(expect="!").output
    assert action.gh_output("dir") == ""


def test_fails_with_a_passphrase_protected_key_and_a_wrong_passphrase(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=protected_key(gen_key), SIGNING_KEY_PASSPHRASE="wrong")
    action.make_deb("hello", "1.0", "amd64")
    assert "Could not finish exporting 'testrepo'" in action.run_repo(expect="!").output
    assert action.gh_output("dir") == ""


def test_signs_with_all_keys_of_signing_key_oldest_first(action: Action) -> None:
    # 2021-01-01 and 2020-01-01 UTC, given newest first
    action.dated_gpg("new", 1609459200, "--quick-gen-key", "New <new@example.invalid>", "ed25519", "sign", "20y")
    action.dated_gpg("old", 1577836800, "--quick-gen-key", "Old <old@example.invalid>", "ed25519", "sign", "20y")
    action.setenv(SIGNING_KEY=action.dated_keys("new", "old"))
    _, keyring_deb = signed(action)
    repo = action.repo_dir()
    # InRelease and Release.gpg carry a valid signature of each key
    for name in ("old", "new"):
        (action.tmp / f"{name}.gpg").write_bytes(action.dated_public_key(name))
    both = action.tmp / "both.gpg"
    both.write_bytes((action.tmp / "old.gpg").read_bytes() + (action.tmp / "new.gpg").read_bytes())
    action.verify_signature(repo, "testrepo", both)
    dists = repo / "dists/testrepo"
    for name in ("old", "new"):
        fpr = action.dated_key(name, "fingerprint")
        assert gpgv_validsig(both, fpr, dists / "InRelease"), name
        assert gpgv_validsig(both, fpr, dists / "Release.gpg", dists / "Release"), name
    listing = gpg(None, "--show-keys", "--with-colons", repo / "gpg.key").decode().splitlines()
    assert len(dict.fromkeys(line for line in listing if line.startswith("fpr"))) == 2
    signwith = f"SignWith: {action.dated_key('old', 'fingerprint')} {action.dated_key('new', 'fingerprint')}"
    assert any(signwith in conf.read_text().split("\n") for conf in state_confs(action))
    # one file per key, version of the newest key material
    assert deb_field(keyring_deb, "Version") == "1:2021-01-01.000000"
    extracted = action.tmp / "keyring"
    run("dpkg-deb", "-x", keyring_deb, extracted, expect=0)
    trusted = extracted / "etc/apt/trusted.gpg.d"
    assert files_equal(trusted / "testrepo-keyring-1577836800.gpg", action.tmp / "old.gpg")
    assert files_equal(trusted / "testrepo-keyring-1609459200.gpg", action.tmp / "new.gpg")


def test_fails_with_an_expired_signing_key(action: Action) -> None:
    # created 2020-01-01, expired 2021
    action.dated_gpg(
        "expired", 1577836800, "--quick-gen-key", "Expired <expired@example.invalid>", "ed25519", "sign", "1y"
    )
    action.setenv(SIGNING_KEY=action.dated_keys("expired"))
    output = action.run_repo(expect=1).output
    assert f"::error title=Unusable signing key::Key {action.dated_key('expired', 'fingerprint')} is expired" in output


def test_presets_the_passphrase_for_a_signing_subkey(action: Action) -> None:
    # the primary key can only certify, signing needs the subkey and its passphrase
    passphrase = PROTECTED_PASSPHRASE
    action.dated_gpg(
        "sub", 1577836800, "--quick-gen-key", "Sub <sub@example.invalid>", "ed25519", "cert", "0", passphrase=passphrase
    )
    fpr = action.dated_key("sub", "fingerprint")
    action.dated_gpg("sub", 1577836801, "--quick-add-key", fpr, "ed25519", "sign", "0", passphrase=passphrase)
    action.setenv(SIGNING_KEY=action.dated_keys("sub", passphrase=passphrase), SIGNING_KEY_PASSPHRASE=passphrase)
    signed(action)
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")


def test_fails_with_a_revoked_signing_key(action: Action) -> None:
    action.dated_gpg(
        "revoked", 1577836800, "--quick-gen-key", "Revoked <revoked@example.invalid>", "ed25519", "sign", "20y"
    )
    fpr = action.dated_key("revoked", "fingerprint")
    home = action.dated_home("revoked")
    # gpg creates a revocation certificate along with the key, ":" guards it against accidental import
    certificate = (home / "openpgp-revocs.d" / f"{fpr}.rev").read_text()
    gpg(home, "--batch", "--quiet", "--import", input=re.sub(r"^:-----BEGIN", "-----BEGIN", certificate, flags=re.M))
    action.setenv(SIGNING_KEY=action.dated_keys("revoked"))
    output = action.run_repo(expect=1).output
    assert f"::error title=Unusable signing key::Key {fpr} is expired, revoked or cannot sign" in output


def test_fails_with_a_key_that_can_only_certify(action: Action) -> None:
    action.dated_gpg("cert", 1577836800, "--quick-gen-key", "Cert <cert@example.invalid>", "ed25519", "cert", "0")
    action.setenv(SIGNING_KEY=action.dated_keys("cert"))
    output = action.run_repo(expect=1).output
    fpr = action.dated_key("cert", "fingerprint")
    assert f"::error title=Unusable signing key::Key {fpr} is expired, revoked or cannot sign" in output


def test_warns_if_a_signing_key_expires_within_30_days(action: Action) -> None:
    # created a year ago, expires in about 15 days
    action.dated_gpg("soon", year_ago(), "--quick-gen-key", "Soon <soon@example.invalid>", "ed25519", "sign", "380d")
    action.setenv(SIGNING_KEY=action.dated_keys("soon"))
    result, _ = signed(action)
    fpr = action.dated_key("soon", "fingerprint")
    assert f"::warning title=Signing key expires soon::Key {fpr} can sign until" in result.output
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")


def test_warns_if_a_signing_subkey_expires_within_30_days_but_not_if_another_one_lasts(action: Action) -> None:
    action.dated_gpg("subs", year_ago(), "--quick-gen-key", "Subs <subs@example.invalid>", "ed25519", "cert", "0")
    fpr = action.dated_key("subs", "fingerprint")
    action.dated_gpg("subs", year_ago() + 1, "--quick-add-key", fpr, "ed25519", "sign", "380d")
    action.setenv(SIGNING_KEY=action.dated_keys("subs"))
    result, _ = signed(action)
    assert "::warning title=Signing key expires soon::" in result.output
    action.dated_gpg("subs", year_ago() + 2, "--quick-add-key", fpr, "ed25519", "sign", "0")
    action.setenv(SIGNING_KEY=action.dated_keys("subs"))
    result, _ = signed(action)
    assert "Signing key expires soon" not in result.output


# --- GNUPGHOME --------------------------------------------------------------------------------------------------------


def test_signs_with_a_fresh_keyring_gnupghome_is_neither_used_nor_touched(action: Action) -> None:
    # 2020-01-01 00:00:00 and 2021-06-01 12:00:00 UTC
    action.dated_gpg("key", 1577836800, "--quick-gen-key", "Dated <dated@example.invalid>", "ed25519", "sign", "20y")
    fpr = action.dated_key("key", "fingerprint")
    # e.g. a persistent self-hosted runner: the environment keyring has the key with its old self-signature
    gpg(None, "--batch", "--quiet", "--import", input=action.dated_public_key("key"))
    action.dated_gpg("key", 1622548800, "--quick-set-expire", fpr, "0")
    action.setenv(SIGNING_KEY=action.dated_key("key", "export-secret-keys"))
    before = list_sigs_digest()
    # comparing all socket dirs (d.*) before and after the run would race with the other tests of a parallel run:
    # check the socket dir of the run's gnupg home (<TMPDIR>/tmp.*/gnupg) by its name instead
    root = socketdir_root(action)
    action.run_repo(expect=0)
    homes = [p / "gnupg" for p in action.tmpdir.glob("tmp.*")]
    assert homes

    # no old signatures merged in: the keyring ships exactly the current key
    deb = pool_keyring(action)
    assert deb_field(deb, "Version") == "1:2021-06-01.120000"
    extracted = action.tmp / "keyring"
    run("dpkg-deb", "-x", deb, extracted, expect=0)
    shipped = extracted / "etc/apt/trusted.gpg.d/testrepo-keyring-1577836800.gpg"
    assert shipped.read_bytes() == action.dated_public_key("key")
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")
    # the environment keyring is unchanged and got no secret key, the temporary keyring is gone
    assert list_sigs_digest() == before
    assert gpg(None, "--list-secret-keys") == b""
    assert not [p for p in action.tmpdir.rglob("gnupg") if p.is_dir()]
    # nor its agent socket dir (without /run/user/<uid> the sockets were inside the removed gnupg home)
    if root is not None:
        assert not [d for d in (gnupg_socketdir(root, home) for home in homes) if d.exists()]


# --- SignWith ---------------------------------------------------------------------------------------------------------


def test_sets_signwith_to_the_keys_for_a_v3_signing_key_id_placeholder_in_an_existing_config(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    fpr = gen_key.fingerprint("plain")
    write_conf(action, f"{CONF}SignWith: ##SIGNING_KEY_ID##\n")
    output = action.run_repo(expect=0).output
    # the placeholder is a comment for reprepro, no longer special: SignWith counts as missing
    assert "::notice title=SignWith added::" in output
    confs = list(action.tmpdir.glob("tmp.*/.repo/testrepo/conf/distributions"))
    assert any(has_line(conf, f"SignWith: {fpr}") for conf in confs)
    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_signs_a_repo_whose_existing_config_lacks_signwith(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, CONF)
    action.make_deb("hello", "1.0", "amd64")
    assert "::notice title=SignWith added::" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_drops_signwith_and_gpg_key_from_an_existing_config_when_unsigned(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    write_conf(action, f"{CONF}signwith: DEADBEEF\n")
    (action.scan_dir / ".repo/gpg.key").write_text("stale\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "::warning title=SignWith removed::" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    assert not (repo / "dists/testrepo/InRelease").exists()
    assert not (repo / "gpg.key").exists()


def test_replaces_a_stale_signwith_of_an_existing_config(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, f"{CONF}SignWith: 0123456789ABCDEF\n")
    (action.scan_dir / ".repo/gpg.key").write_text("stale\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "::notice title=SignWith updated::" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    assert (repo / "gpg.key").read_text().split("\n")[0] == "-----BEGIN PGP PUBLIC KEY BLOCK-----"


def test_a_whitespace_only_line_does_not_end_the_stanza_for_signwith_like_reprepro(
    action: Action, gen_key: KeyGen
) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, "Codename: testrepo\nComponents: main\n \t\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "::notice title=SignWith updated::" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    action.verify_signature(repo, "testrepo", repo / "gpg.key")


def test_replaces_a_multi_line_signwith(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    multiline_signwith_config(action)
    action.make_deb("hello", "1.0", "amd64")
    assert "::notice title=SignWith updated::" in action.run_repo(expect=0).output
    repo = action.repo_dir()
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")
    assert has_line(action.repo_dir() / RELEASE, "Components: main")
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    confs = [f for d in action.tmpdir.glob("tmp.*/.repo/testrepo/conf") for f in d.rglob("*") if f.is_file()]
    assert confs
    assert not [f for f in confs if b"FEDCBA9876543210" in f.read_bytes()]


def test_removes_a_multi_line_signwith_when_unsigned(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    multiline_signwith_config(action)
    action.make_deb("hello", "1.0", "amd64")
    assert "::warning title=SignWith removed::" in action.run_repo(expect=0).output
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")
    assert not (action.repo_dir() / "dists/testrepo/InRelease").exists()


def test_removes_a_signwith_without_key_ids_when_unsigned(action: Action) -> None:
    action.setenv(ALLOW_UNSIGNED="true")
    # the placeholder of the former template is a comment for reprepro, as are the other values
    for signwith in ("SignWith: ##SIGNING_KEY_ID##", "SignWith:#c\n 0123456789ABCDEF", "SignWith:\n 0123456789ABCDEF"):
        shutil.rmtree(action.scan_dir / ".repo", ignore_errors=True)
        write_conf(action, f"{CONF}{signwith}\n")
        action.make_deb("hello", "1.0", "amd64")
        assert "::warning title=SignWith removed::" in action.run_repo(expect=0).output, signwith
        assert not (action.repo_dir() / "dists/testrepo/InRelease").exists(), signwith


def test_keeps_a_signwith_key_after_a_comment_only_first_line(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, f"{CONF}SignWith:#c\n {plain_fingerprint(gen_key)}\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "title=SignWith" not in action.run_repo(expect=0).output
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")


def test_a_comment_inside_a_multi_line_signwith_does_not_end_it_like_reprepro(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(
        action,
        "Codename: testrepo\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n# keep me\n FEDCBA9876543210\n"
        "Components: main\n",
    )
    action.make_deb("hello", "1.0", "amd64")
    action.run_repo(expect=0)
    repo = action.repo_dir()
    assert has_line(action.repo_dir() / RELEASE, "Architectures: amd64")
    assert has_line(action.repo_dir() / RELEASE, "Components: main")
    action.verify_signature(repo, "testrepo", repo / "gpg.key")
    (conf,) = action.tmpdir.rglob(".repo/testrepo/conf/distributions")
    text = conf.read_text()
    assert "FEDCBA9876543210" not in text
    assert "# keep me" in text.split("\n")


def test_no_signwith_notice_for_an_unchanged_signwith_with_a_comment(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, f"{CONF}SignWith: {plain_fingerprint(gen_key)} # current key\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "title=SignWith" not in action.run_repo(expect=0).output
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")


def test_adds_signwith_to_a_signwith_with_only_a_comment(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(action, f"{CONF}SignWith: # no key yet\n")
    action.make_deb("hello", "1.0", "amd64")
    assert "::notice title=SignWith added::" in action.run_repo(expect=0).output
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")


def test_no_signwith_notice_for_an_unchanged_signwith_in_a_crlf_config(action: Action, gen_key: KeyGen) -> None:
    action.setenv(SIGNING_KEY=plain_key(gen_key))
    write_conf(
        action,
        f"Codename: testrepo\r\nComponents: main\r\nArchitectures: amd64\r\nSignWith: {plain_fingerprint(gen_key)}\r\n",
    )
    action.make_deb("hello", "1.0", "amd64")
    assert "title=SignWith" not in action.run_repo(expect=0).output
    action.verify_signature(action.repo_dir(), "testrepo", action.repo_dir() / "gpg.key")
