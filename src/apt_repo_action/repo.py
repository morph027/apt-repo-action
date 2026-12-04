"""Create the repository: reprepro config, package selection, signing and the output dir."""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from pathlib import Path

from . import config, gha, gpg, keyring, packages, proc, reprepro_conf
from .config import Config, Paths
from .published import Published
from .reprepro import Reprepro


def _make_paths() -> Paths:
    # honours TMPDIR, kept after the run (tests and debugging look at tmpdir/.repo)
    tmpdir = Path(tempfile.mkdtemp(prefix="tmp."))
    repodir = Path(tempfile.mkdtemp(prefix="tmp."))
    return Paths(tmpdir=tmpdir, repodir=repodir)


def _check_dirs(cfg: Config) -> None:
    if not cfg.scan_dir.is_dir():
        gha.fail("Missing scan-dir", f"scan-dir {cfg.scan_dir} does not exist.")
    # a set but missing import dir means broken wiring, the old packages would silently drop out of the repo
    if cfg.import_dir is not None and not cfg.import_dir.is_dir():
        gha.fail("Missing import dir", f"IMPORT_DIR {cfg.import_dir} does not exist.")
    if cfg.override.endswith("/"):
        gha.fail("Invalid override", f"override {cfg.override} ends with '/', it has to be a file.")


def _check_signing(cfg: Config) -> None:
    if cfg.signing_enabled:
        return
    if cfg.signing_key_passphrase:
        # a passphrase without a key almost certainly means a missing/misnamed secret
        gha.fail(
            "Missing signing-key",
            "signing-key-passphrase is set but signing-key is empty. Check that the signing-key secret exists and is "
            "available to this workflow run.",
        )
    if not cfg.allow_unsigned:
        # fail closed: an empty secret (typo, fork PR, Dependabot, ...) must not silently downgrade a signed repo
        gha.fail(
            "Missing signing-key",
            "signing-key is empty. Provide a signing-key, or set allow-unsigned: true to explicitly publish an "
            "unsigned repository.",
        )
    gha.warning(
        "Unsigned repository",
        "No signing-key provided, so the repository will be published unsigned. Without a signature, clients cannot "
        "verify that packages are authentic and untampered, and APT will only accept the repo when explicitly marked "
        "as trusted (e.g. [trusted=yes]). Providing a signing-key is strongly recommended.",
    )


def _architectures(cfg: Config) -> tuple[list[str], list[str]]:
    """(architectures of a new config, detected architectures). Without the architectures input: the architectures
    of the imported and scanned packages (the keyring package and the published copies of rebuilds add none)."""
    if cfg.architectures:
        return list(cfg.architectures), []
    detected = packages.detect_architectures([cfg.import_dir, cfg.scan_dir])
    gha.echo(f"Detected architectures: {' '.join(detected) or 'none'}")
    archs = list(detected)
    # a new config needs a binary architecture: amd64 for only arch-independent or source packages (or none)
    if not archs or archs[0] == "source":
        archs = ["amd64", *archs]
    return archs, detected


def _prepare_config(cfg: Config, paths: Paths, architectures: list[str], fingerprints: list[str]) -> None:
    existing = cfg.scan_dir / ".repo"
    conf = paths.state / cfg.repo_name / "conf"
    if existing.is_dir():
        if cfg.override:
            gha.warning(
                "Override ignored",
                f"override is ignored because scan-dir/.repo exists, set DebOverride in {cfg.repo_name}/conf/"
                "distributions instead.",
            )
        try:
            # symlinks are copied as the files they point to: reprepro and the config edits see regular files
            shutil.copytree(existing, paths.state, symlinks=False, dirs_exist_ok=True)
        except OSError as exc:  # incl. shutil.Error (e.g. a dangling symlink)
            gha.fail("Invalid reprepro state", f"Could not copy {existing}: {exc}")
        if not (conf / "distributions").exists():
            gha.fail("Missing reprepro config", f"{existing} has no {cfg.repo_name}/conf/distributions.")
        return
    # new repository
    conf.mkdir(parents=True, exist_ok=True)
    override = Path(cfg.override) if cfg.override else None
    if override is not None and not override.is_file():
        gha.fail("Missing override", f"override file {cfg.override} does not exist.")
    reprepro_conf.write_new_distributions(
        conf / "distributions",
        origin=cfg.origin,
        suite=cfg.suite,
        label=cfg.label,
        codename=cfg.codename,
        components=" ".join(cfg.components),
        architectures=" ".join(architectures),
        signwith=" ".join(fingerprints) if cfg.signing_enabled else None,
        limit=cfg.limit,
        deb_override=override.name if override else None,
    )
    if override is not None:
        shutil.copyfile(override, conf / override.name)


def _update_config(cfg: Config, dist_confs: list[Path], detected: list[str]) -> None:
    for dist_conf in dist_confs:
        # components and detected architectures missing in the stanza of the codename, e.g. a package of a new
        # architecture (only the actually detected ones, not the amd64 fallback of a new config)
        for component in cfg.components:
            reprepro_conf.append_component(dist_conf, cfg.codename, component)
        for arch in reprepro_conf.add_architectures(dist_conf, cfg.codename, detected):
            gha.notice(
                "Architecture added",
                f"Added {arch} to Architectures of {cfg.codename} in {reprepro_conf.repo_relative(dist_conf)}.",
            )


def _signwith(cfg: Config, paths: Paths, dist_confs: list[Path], fingerprints: list[str]) -> None:
    gpg_key = paths.state / "gpg.key"
    if not cfg.signing_enabled:
        # no key to sign with: drop SignWith from existing config and the stale public key
        for dist_conf in dist_confs:
            if reprepro_conf.set_signwith(dist_conf, "")[1]:
                gha.warning(
                    "SignWith removed",
                    f"Removed SignWith from {reprepro_conf.repo_relative(dist_conf)} because no signing-key was "
                    "provided.",
                )
        gpg_key.unlink(missing_ok=True)
        return
    keys = " ".join(fingerprints)
    # always from the current signing-key, a key rotation must reach gpg.key
    gpg_key.write_bytes(gpg.export(fingerprints, armor=True))
    for dist_conf in dist_confs:
        rel = reprepro_conf.repo_relative(dist_conf)
        # every distribution stanza signs with exactly the keys of signing-key (e.g. config created by a previous
        # unsigned run, or a key rotation)
        before, _ = reprepro_conf.set_signwith(dist_conf, keys)
        if not before:
            gha.notice("SignWith added", f"Added missing SignWith to {rel}, the repository will be signed from now on.")
        elif before != sorted(set(fingerprints)):
            gha.notice("SignWith updated", f"SignWith of {rel} set to the keys of signing-key: {keys}")


def _warn_override_case(file: str) -> None:
    """reprepro only honours "Section"/"Priority" in override files, other spellings are likely typos."""
    for line in reprepro_conf.override_case_warnings(file):
        gha.warning(
            "Override field ignored",
            f"{reprepro_conf.repo_relative(file)}:{line} is ignored by reprepro for the section/priority, use "
            "Section or Priority.",
        )


# read once by config.load, then removed from the environment: no child (reprepro, nfpm, the long-lived gpg-agent)
# inherits them (the URLs may contain a password)
SECRET_VARIABLES = ("SIGNING_KEY", "SIGNING_KEY_PASSPHRASE", "IMPORT_FROM_REPO", "PUBLISHED_URL")


def main() -> None:
    paths = _make_paths()
    try:
        cfg = config.load()
    finally:
        for name in SECRET_VARIABLES:
            os.environ.pop(name, None)
    _run(cfg, paths)


def _run(cfg: Config, paths: Paths) -> None:
    _check_dirs(cfg)
    _check_signing(cfg)
    # the currently published repository, to keep published packages and the keyring version consistent even
    # without (full) import
    published = Published(cfg, paths)
    # signed: fresh keyring, no old signatures merge into the exported key, neither secret key nor cached passphrase
    # stay behind (removed when the block is left, also on errors and signals)
    with gpg.home(paths) if cfg.signing_enabled else contextlib.nullcontext():
        fingerprints: list[str] = []
        keyring_debs: list[Path] | None = None
        if cfg.signing_enabled:
            fingerprints = gpg.import_keys(cfg.signing_key)
            gpg.check_keys(fingerprints)
        # the signing keys verify the published index (unsigned: not verified)
        published.load(cfg.codename, fingerprints)
        if cfg.signing_enabled:
            if cfg.signing_key_passphrase:
                gpg.preset_passphrase(fingerprints, cfg.signing_key_passphrase)
            keyring_debs = keyring.build(cfg, paths, fingerprints, published)
        _publish(cfg, paths, published, fingerprints, keyring_debs)


def _publish(
    cfg: Config, paths: Paths, published: Published, fingerprints: list[str], keyring_debs: list[Path] | None
) -> None:
    architectures, detected = _architectures(cfg)
    _prepare_config(cfg, paths, architectures, fingerprints)

    conf_dir = paths.state / cfg.repo_name / "conf"
    dist_confs = reprepro_conf.distribution_files(conf_dir)
    _update_config(cfg, dist_confs, detected)
    _signwith(cfg, paths, dist_confs, fingerprints)

    repo = Reprepro(cfg, paths)
    # before the selection: packages whose pool file is missing have to be added again
    repo.remove_missing()

    candidates = packages.collect(cfg, paths, published, keyring_debs)

    def override(field: str) -> str:
        return reprepro_conf.override_file(
            dist_confs,
            field,
            cfg.codename,
            basedir=repo.basedir,
            conf_dir=conf_dir,
            home=os.environ.get("HOME", ""),
            cwd=os.getcwd(),
        )

    deb_override = override("DebOverride")
    _warn_override_case(deb_override)
    _warn_override_case(override("DscOverride"))

    selection = packages.Selector(cfg, paths, published, repo, deb_override).select(candidates)
    if selection.changed > 0 and cfg.fail_on_changed_package:
        gha.fail(
            "Changed packages",
            f"{selection.changed} package(s) differ from the published one with the same name, version and "
            "architecture, see above. Bump their versions.",
        )

    for (needs_section, needs_priority), group in sorted(selection.debs.items()):
        options = [*(["-S", cfg.section] if needs_section else []), *(["-P", cfg.priority] if needs_priority else [])]
        repo.includedeb(options, group)
    for dsc in selection.dscs:
        repo.includedsc(dsc)

    if not cfg.signing_enabled:
        repo.remove_unsigned_keyring()
    # always (re-)export, so a changed SignWith (signed <-> unsigned) is applied even if no packages changed.
    # reprepro writes InRelease/Release.gpg when signing and deletes stale ones otherwise.
    repo.export()

    # pool is missing for an empty repo
    (repo.basedir / "pool").mkdir(parents=True, exist_ok=True)
    for name in ("dists", "pool"):
        shutil.copytree(repo.basedir / name, paths.repodir / name, symlinks=True, dirs_exist_ok=True)
    if cfg.signing_enabled:
        shutil.copyfile(paths.state / "gpg.key", paths.repodir / "gpg.key")
    # See https://github.com/actions/upload-pages-artifact#example-permissions-fix-for-linux
    proc.run(["chmod", "-R", "+rX", paths.repodir])

    gha.set_outputs(
        dir=str(paths.repodir),
        # empty if unsigned
        keyring=cfg.keyring_name if cfg.signing_enabled else "",
        # effective values (defaults applied), e.g. for the APT source line of the repo
        repo_name=cfg.repo_name,
        codename=cfg.codename,
        components=" ".join(cfg.components),
    )
