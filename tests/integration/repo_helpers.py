"""Helpers shared by the test_repo_*.py modules (bin/repo.sh end to end).

- ``plain_key(gen_key)`` / ``protected_key(gen_key)``: armored secret keys of the ``gen_key`` fixture, the latter
  protected with ``PROTECTED_PASSPHRASE``.
- ``write_conf(action, text)``: reprepro config (conf/distributions) of an existing state in scan-dir/.repo, written
  byte for byte (no newline translation).
- ``changed_package_in_db(action) -> str``: state with hello 1.0 in the db and a changed rebuild in scan-dir/new,
  returns the sha256 of the published copy.
- ``run_signed(action) -> (Result, Path | None)``: bin/repo.sh with a fresh GITHUB_OUTPUT, returns its result and the
  published keyring package with the highest version.
- ``signed(action) -> (Result, Path)``: ``run_signed``, fails without keyring package; ``pool_keyring(action)``: the
  single keyring package in the pool, ``packages_index(action, arch, codename)``: Packages of the last run's repo.
- ``matches_glob(output, *parts) -> bool``: the parts occur in this order.
- ``same_version_keyring(action, gen_key, "metadata" | "keys") -> Path``: imported keyring package derived from the
  freshly built one in IMPORT_DIR (exported), returns its path.
- ``readme_summary(action, page_url) -> str``: the "Adding summary" step of the README usage example run with the
  outputs of the last bin/repo.sh run, returns the rendered summary.
- ``stanza_field(index, name, field) -> str``: field value of a package stanza of a Packages/Sources file.
- ``sources_index(action) -> Path``: gunzipped Sources of testrepo/main (``<tmp>/Sources``).
- ``rebuild_with_version(action, deb, unpack, version, target) -> Path``: unpack ``deb`` to ``unpack``, set its
  Version, remove ``deb`` and build ``target`` from it.
- ``published_keyring_version(action, gen_key, change, version) -> Path``: ``same_version_keyring`` with this
  version, as IMPORT_DIR/testrepo-keyring_published_all.deb.
- ``rotate_to_newer_key(action) -> str``: two dated keys, then only the newer one, returns the bumped version.
- ``socketdir_root(action) -> Path | None`` / ``gnupg_socketdir(root, home) -> Path``: agent socket dir of a gnupg
  home (gpg's naming ``d.<zbase32 of sha1(home)>``, checked against gpgconf), without creating it.
"""

from __future__ import annotations

import gzip
import hashlib
import re
import shutil
from pathlib import Path
from typing import Literal

import yaml

from .helpers import (
    ROOT,
    Action,
    KeyGen,
    Result,
    built_keyrings,
    deb_field,
    run,
    sha256,
    version_gt,
)

# shell and option special characters, must survive the way to gpg-preset-passphrase unchanged
PROTECTED_PASSPHRASE = "-s3cr3t pass \"q\" 'x' $HOME \\ end"
# minimal reprepro config of an existing state
CONF = "Codename: testrepo\nComponents: main\nArchitectures: amd64\n"
# indexes of the default distribution, relative to the repo dir
AMD64 = "dists/testrepo/main/binary-amd64/Packages"
RELEASE = "dists/testrepo/Release"


def plain_key(gen_key: KeyGen) -> str:
    """Armored secret key without passphrase."""
    return gen_key("plain")


def protected_key(gen_key: KeyGen) -> str:
    """Armored secret key protected with ``PROTECTED_PASSPHRASE``."""
    return gen_key("protected", PROTECTED_PASSPHRASE)


def conf_dir(action: Action) -> Path:
    """``<scan dir>/.repo/testrepo/conf`` (created)."""
    path = action.scan_dir / ".repo" / "testrepo" / "conf"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_conf(action: Action, text: str) -> Path:
    """Write the reprepro config (conf/distributions) of an existing state, byte for byte."""
    distributions = conf_dir(action) / "distributions"
    distributions.write_bytes(text.encode())
    return distributions


def changed_package_in_db(action: Action) -> str:
    """Existing repo db with hello 1.0 and a rebuild with different content in scan-dir/new, returns the sha256 of
    the published copy."""
    write_conf(action, CONF)
    old = action.tmp / "old"
    action.make_deb("hello", "1.0", "amd64", old)
    state = action.scan_dir / ".repo" / "testrepo"
    action.run("reprepro", "-b", state, "includedeb", "testrepo", old / "hello_1.0_amd64.deb", expect=0)
    original = sha256(state / "pool/main/h/hello/hello_1.0_amd64.deb")

    # same name/version/arch but different content: reprepro would refuse it, so it must be skipped
    new = action.rebuild_changed_deb("hello", "1.0", "amd64", action.scan_dir / "new" / "hello_1.0_amd64.deb")
    assert sha256(old / "hello_1.0_amd64.deb") != sha256(new)
    return original


def run_signed(action: Action) -> tuple[Result, Path | None]:
    """Run bin/repo.sh (expect 0) with a fresh GITHUB_OUTPUT, returns the result and the published keyring package
    with the highest version (None if there is none; file names do not sort like versions)."""
    action.github_output.write_text("")
    result = action.run_repo(expect=0)
    keyring_deb: Path | None = None
    for deb in (action.repo_dir() / "pool").rglob("testrepo-keyring_*_all.deb"):
        if keyring_deb is None:
            keyring_deb = deb
            continue
        if version_gt(deb_field(deb, "Version"), deb_field(keyring_deb, "Version")):
            keyring_deb = deb
    return result, keyring_deb


def same_version_keyring(action: Action, gen_key: KeyGen, change: Literal["metadata", "keys"]) -> Path:
    """Imported keyring package derived from the freshly built one (``built_keyrings``): other Maintainer
    (metadata) or the plain key appended to the key file (keys). Exports IMPORT_DIR (``<tmp>/import``), returns the
    package."""
    built = built_keyrings(action.tmpdir)[0]
    src = action.tmp / "same-version-keyring"
    shutil.rmtree(src, ignore_errors=True)
    run("dpkg-deb", "-R", built, src, expect=0)
    if change == "metadata":
        control = src / "DEBIAN/control"
        text = control.read_text()
        control.write_text(
            re.sub(r"^Maintainer: .*$", "Maintainer: Someone Else <else@example.invalid>", text, flags=re.M)
        )
    else:
        gen_key("plain")
        for keyfile in (src / "etc/apt/trusted.gpg.d").glob("*.gpg"):
            with keyfile.open("ab") as out:
                out.write(gen_key.path("plain").read_bytes())
    import_dir = action.tmp / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    action.setenv(IMPORT_DIR=str(import_dir))
    deb = import_dir / built.name
    run("dpkg-deb", "--root-owner-group", "--build", src, deb, expect=0)
    return deb


def readme_summary(action: Action, page_url: str) -> str:
    """The "Adding summary" step of the README usage example, fed with the outputs of the last run, returns the
    rendered GITHUB_STEP_SUMMARY."""
    lines = (ROOT / "README.md").read_text().split("\n")
    # the first yaml block after "## Usage Example"
    start = next(i for i, line in enumerate(lines) if line.startswith("## Usage Example"))
    yaml_start = next(i for i in range(start + 1, len(lines)) if lines[i] == "```yaml")
    end = next(i for i in range(yaml_start + 1, len(lines)) if lines[i] == "```")
    workflow = yaml.safe_load("\n".join(lines[yaml_start + 1 : end]))
    steps = [step for step in workflow["jobs"]["deploy"]["steps"] if step.get("name") == "Adding summary"]
    assert steps and steps[0].get("run", "").strip(), "no Adding summary step in the README usage example"
    script = action.tmp / "summary.sh"
    script.write_text(steps[0]["run"])
    summary = action.tmp / "summary.md"
    action.run(
        "bash", "-eu", script,
        expect=0,
        GITHUB_STEP_SUMMARY=str(summary), PAGE_URL=page_url,
        KEYRING=action.gh_output("keyring"), REPO_NAME=action.gh_output("repo-name"),
        CODENAME=action.gh_output("codename"), COMPONENTS=action.gh_output("components"),
    )  # fmt: skip
    return summary.read_text()


def stanza_field(index: Path, name: str, field: str) -> str:
    """Value of the first ``<field>:`` line in the stanza of package ``name`` of a Packages/Sources file ("" if
    there is none)."""
    in_pkg = False
    for line in index.read_text().split("\n"):
        if line.startswith("Package: "):
            words = line.split()
            in_pkg = len(words) > 1 and words[1] == name
        if in_pkg and line.startswith(f"{field}: "):
            return line[len(field) + 2 :]
    return ""


def sources_index(action: Action) -> Path:
    """reprepro exports Sources gzipped only: the gunzipped Sources of testrepo/main as ``<tmp>/Sources``."""
    sources = action.tmp / "Sources"
    sources.write_bytes(gzip.decompress((action.repo_dir() / "dists/testrepo/main/source/Sources.gz").read_bytes()))
    return sources


def plain_fingerprint(gen_key: KeyGen) -> str:
    """Fingerprint of the plain key."""
    return gen_key.fingerprint("plain")


def rebuild_with_version(action: Action, deb: Path, unpack: Path, version: str, target: Path) -> Path:
    """Unpack ``deb`` to ``unpack``, set its Version, remove ``deb`` and build ``target`` from it."""
    shutil.rmtree(unpack, ignore_errors=True)
    run("dpkg-deb", "-R", deb, unpack, expect=0)
    control = unpack / "DEBIAN/control"
    control.write_text(re.sub(r"^Version: .*$", f"Version: {version}", control.read_text(), flags=re.M))
    deb.unlink()
    run("dpkg-deb", "--root-owner-group", "--build", unpack, target, expect=0)
    return target


def published_keyring_version(
    action: Action, gen_key: KeyGen, change: Literal["metadata", "keys"], version: str
) -> Path:
    """Published keyring package with other keys (or the same keys: metadata) and this version,
    IMPORT_DIR/testrepo-keyring_published_all.deb."""
    deb = same_version_keyring(action, gen_key, change)
    target = deb.parent / "testrepo-keyring_published_all.deb"
    return rebuild_with_version(action, deb, action.tmp / "version-scheme", version, target)


def multiline_signwith_config(action: Action) -> Path:
    """Distributions file with a multi-line SignWith between other fields."""
    return write_conf(
        action,
        "Codename: testrepo\nArchitectures: amd64\nSignWith: 0123456789ABCDEF\n FEDCBA9876543210\nComponents: main\n",
    )


def rotate_to_newer_key(action: Action) -> str:
    """Signed with two keys, then only the newer one, returns the bumped keyring version."""
    # key 1 from 2020-01-01, key 2 from 2021-01-01 (UTC)
    action.dated_gpg("one", 1577836800, "--quick-gen-key", "One <one@example.invalid>", "ed25519", "sign", "20y")
    action.dated_gpg("two", 1609459200, "--quick-gen-key", "Two <two@example.invalid>", "ed25519", "sign", "20y")
    action.setenv(SIGNING_KEY=action.dated_keys("one", "two"))
    action.make_deb("hello", "1.0", "amd64")
    run_signed(action)
    action.reuse_state()
    action.setenv(SIGNING_KEY=action.dated_keys("two"))
    result, keyring_deb = run_signed(action)
    assert "::notice title=Keyring version bumped::" in result.output
    assert keyring_deb is not None
    bumped_version = deb_field(keyring_deb, "Version")
    assert bumped_version == "1:2021-01-01.000001"
    return bumped_version


ZBASE32 = "ybndrfg8ejkmcpqxot1uwisza345h769"


def gnupg_socketdir(root: Path, home: Path) -> Path:
    """Agent socket dir of a non-default gnupg home without creating it: ``<root>/d.<suffix>``, suffix the zbase32
    encoding of the first 120 bits of sha1(home) (gnupg common/homedir.c), root from ``socketdir_root``."""
    bits = int.from_bytes(hashlib.sha1(str(home).encode(), usedforsecurity=False).digest()[:15])
    suffix = "".join(ZBASE32[(bits >> (115 - 5 * i)) & 31] for i in range(24))
    return root / f"d.{suffix}"


def socketdir_root(action: Action) -> Path | None:
    """Parent of ``gpgconf --list-dirs socketdir`` on the test's GNUPGHOME, fails unless ``gnupg_socketdir`` names
    the socket dir like gpgconf does. None if there is no /run/user/<uid>: gpg then puts the sockets into the gnupg
    home itself (no separate socket dir to check)."""
    listed = Path(run("gpgconf", "--list-dirs", "socketdir", expect=0).output.strip())
    if listed.resolve() == action.gnupghome.resolve():
        return None
    assert listed == gnupg_socketdir(listed.parent, action.gnupghome), f"unexpected socket dir naming: {listed}"
    return listed.parent


def packages_index(action: Action, arch: str = "amd64", codename: str = "testrepo") -> Path:
    """Packages index of the last run's repo."""
    return action.repo_dir() / "dists" / codename / "main" / f"binary-{arch}" / "Packages"


def signed(action: Action) -> tuple[Result, Path]:
    """``run_signed``, fails if there is no keyring package."""
    result, keyring_deb = run_signed(action)
    assert keyring_deb is not None, "no keyring package in the pool"
    return result, keyring_deb


def pool_keyring(action: Action) -> Path:
    """The (single) keyring package in the pool of the last run's repo."""
    (deb,) = (action.repo_dir() / "pool").rglob("testrepo-keyring_*_all.deb")
    return deb


def matches_glob(output: str, *parts: str) -> bool:
    """The parts occur in this order in the output."""
    return re.search(".*".join(map(re.escape, parts)), output, re.S) is not None
