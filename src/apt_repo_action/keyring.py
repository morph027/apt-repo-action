"""The keyring package: ships the signing keys to clients."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import debs, gha, gpg, proc
from .config import Config, Paths

if TYPE_CHECKING:
    from .published import Published

_VERSION_RE = re.compile(r"([0-9]+):([0-9]{4})-([0-9]{2})-([0-9]{2})(\.([0-9]{2})([0-9]{2})([0-9]{2}))?")
_EPOCH_RE = re.compile(r"([0-9]+):")


# --- version ---------------------------------------------------------------------------------------------------


def parse_version(version: str) -> tuple[int, int] | None:
    """Epoch and unix time of a keyring version <epoch>:YYYY-MM-DD[.HHMMSS], None for other formats (incl.
    impossible dates)."""
    m = _VERSION_RE.fullmatch(version)
    if not m:
        return None
    y, mo, d = int(m.group(2)), int(m.group(3)), int(m.group(4))
    h, mi, s = (int(m.group(i)) for i in (6, 7, 8)) if m.group(5) else (0, 0, 0)
    t = gpg.to_unix(y, mo, d, h, mi, s)
    if t is None:
        return None
    return int(m.group(1)), t


def foreign_epoch(version: str) -> int:
    """Epoch of a version in another format (e.g. set manually), 0 if none."""
    m = _EPOCH_RE.match(version)
    return int(m.group(1)) if m else 0


def strip_epoch(version: str) -> str:
    return version.split(":", 1)[-1]


@dataclass(frozen=True)
class Decision:
    deb_epoch: int
    version: str
    # unix time of the version, used for the mtime
    time: int
    # published keyring package ships the same keys: its version is kept
    keep_published: bool = False
    # (title, message) of the notice
    notice: tuple[str, str] | None = None


def _format_version(t: int) -> str | None:
    try:
        return gpg.format_version(t)
    except (ValueError, OverflowError):
        return None


def decide_version(
    keyring_time: int,
    published_version: str | None,
    ships_same_keys: Callable[[], bool],
    taken: Callable[[str], bool],
) -> Decision:
    """Version <deb epoch>:YYYY-MM-DD.HHMMSS of the newest key material.

    Epoch 1 keeps upgrades working from the former (unix timestamp) versions, the time suffix sorts after the former
    date-only versions and separates key updates on the same day. Never a lower or equal version than the published
    one for different keys, the version of the published keyring package is kept if it ships the same keys.
    ``ships_same_keys`` is only called if needed, ``taken`` tells if a version (without epoch) is already used.
    """
    deb_epoch = 1
    time = keyring_time
    version = gpg.format_version(time)
    if published_version is None:
        return Decision(deb_epoch, version, time)
    parsed = parse_version(published_version)
    if parsed is not None:
        published_deb_epoch, published_time = parsed
    else:
        published_deb_epoch, published_time = foreign_epoch(published_version), 0
    # not for epoch 0, nfpm cannot reproduce it: such a version gets a new one in epoch 1
    if parsed is not None and published_deb_epoch >= 1 and ships_same_keys():
        return Decision(published_deb_epoch, strip_epoch(published_version), published_time, keep_published=True)
    # other keys (or a foreign version format): a higher version than the published one, within its epoch
    deb_epoch = max(deb_epoch, published_deb_epoch)
    notice: tuple[str, str] | None = None
    if not debs.version_gt(f"{deb_epoch}:{version}", published_version):
        bumped = _format_version(published_time + 1) if parsed is not None else None
        if bumped is not None:
            notice = (
                "Keyring version bumped",
                f"The keys changed, but {deb_epoch}:{version} would not be higher than the published "
                f"{published_version}",
            )
            time, version = published_time + 1, bumped
        else:
            notice = (
                "Keyring epoch raised",
                f"The published {published_version} has another version format and is not lower than "
                f"{deb_epoch}:{version}",
            )
            deb_epoch = published_deb_epoch + 1
    # pool file names do not contain the epoch: a version used in another epoch would collide
    while taken(version):
        time += 1
        version = gpg.format_version(time)
    if notice is not None:
        # after the collision check, so the notice shows the version actually built
        notice = (notice[0], f"{notice[1]}, using {deb_epoch}:{version}.")
    return Decision(deb_epoch, version, time, notice=notice)


def keyring_file_name(keyring_name: str, creation_date: str, fingerprint: str, exists: Callable[[str], bool]) -> str:
    """The creation date identifies the key and keeps the file name stable across key updates, the fingerprint
    suffix separates two keys created in the same second."""
    name = f"{keyring_name}-{creation_date}.gpg"
    if exists(name):
        name = f"{keyring_name}-{creation_date}-{fingerprint[-16:]}.gpg"
    return name


def nfpm_env() -> dict[str, str]:
    """The environment of nfpm: no variable of the job (secrets, tokens, credentialed URLs) can be expanded into the
    package."""
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    for name in ("HOME", "TMPDIR"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def dollar_inputs(cfg: Config) -> list[str]:
    """Inputs with a ``$`` that end up in a field nfpm expands environment variables in (name, maintainer,
    description, homepage)."""
    keyring_input = cfg.keyring_name.removesuffix("-keyring")
    inputs = [
        ("maintainer", cfg.maintainer),
        ("homepage", cfg.homepage),
        ("repo-name", cfg.repo_name),
        # only if set explicitly (it defaults to repo-name)
        ("keyring-name", keyring_input if keyring_input != cfg.repo_name else ""),
    ]
    return [name for name, value in inputs if "$" in value]


def warn_dollar_inputs(cfg: Config) -> None:
    for name in dollar_inputs(cfg):
        gha.warning(
            "Keyring metadata",
            f'{name} contains "$", which nfpm expands as an environment variable (with a minimal environment, mostly '
            'to an empty string). Avoid "$" in maintainer, homepage, repo-name and keyring-name.',
        )


def nfpm_config(cfg: Config, decision: Decision, files: Iterable[str]) -> str:
    """The nfpm config of the keyring package. JSON is YAML: every value stays a plain string, whatever it contains.
    nfpm expands environment variables in name, maintainer, description and homepage (run nfpm with
    :func:`nfpm_env`, see :func:`warn_dollar_inputs`). Not in section, priority and the contents paths."""
    config = {
        "name": cfg.keyring_name,
        "arch": "all",
        # 1 unless raised above a published version in another format
        "epoch": str(decision.deb_epoch),
        "version": decision.version,
        "version_schema": "none",
        "maintainer": cfg.maintainer,
        "description": f"{cfg.repo_name} keyring",
        "section": cfg.section or "misc",
        "priority": cfg.priority or "optional",
        "homepage": cfg.homepage,
        # RFC 3339 timestamp of the newest key material (keys, subkeys, signatures), same as the version
        "mtime": gpg.format_mtime(decision.time),
        # src paths are relative to the keyring dir
        "contents": [{"src": f"trusted.gpg.d/{f}", "dst": "/etc/apt/trusted.gpg.d/"} for f in files],
    }
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"


# --- package files ---------------------------------------------------------------------------------------------


def _files(root: Path) -> dict[str, bytes] | None:
    """{relative path: content} of the regular files below root, None if root is no dir or the tree contains
    anything else (symlinks, devices, ...) or cannot be read."""
    if root.is_symlink() or not root.is_dir():
        return None
    files: dict[str, bytes] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_raise):
            for name in dirnames:
                if os.path.islink(os.path.join(dirpath, name)):
                    return None
            for name in filenames:
                path = Path(dirpath, name)
                if path.is_symlink() or not path.is_file():
                    return None
                files[path.relative_to(root).as_posix()] = path.read_bytes()
    except OSError:
        return None
    return files


def _raise(exc: OSError) -> None:
    raise exc


def same_tree(a: Path, b: Path) -> bool:
    """Do both dirs hold the same regular files (path and content)? Never for symlinks or other file types."""
    files = _files(a)
    return files is not None and files == _files(b)


def published_keyrings(cfg: Config, paths: Paths) -> list[tuple[Path, str]]:
    """(deb, version) of the keyring packages that are published (imported, downloaded via published-url or in an
    existing reprepro state)."""
    found = []
    dirs = (cfg.import_dir, paths.published_keyring, cfg.scan_dir / ".repo" / cfg.repo_name / "pool")
    for directory in dirs:
        for deb in debs.find_packages(directory):
            if not (deb.name.startswith(f"{cfg.keyring_name}_") and deb.name.endswith(".deb")):
                continue
            fields = debs.control_or_none(deb)
            if fields is not None and debs.get(fields, "Package") == cfg.keyring_name:
                found.append((deb, debs.get(fields, "Version")))
    return found


def newest(keyrings: Iterable[tuple[Path, str]]) -> tuple[Path, str] | None:
    result: tuple[Path, str] | None = None
    for deb, version in keyrings:
        if result is None or debs.version_gt(version, result[1]):
            result = (deb, version)
    return result


def version_taken(versions: Iterable[str], version: str) -> bool:
    """Is the version (without epoch) used by one of the versions, in any epoch?"""
    return any(strip_epoch(v) == version for v in versions)


def _extract(deb: Path, workdir: Path) -> Path | None:
    extracted = Path(tempfile.mkdtemp(prefix="keyring-compare.", dir=workdir))
    if proc.run(["dpkg-deb", "-x", deb, extracted], check=False).returncode != 0:
        return None
    return extracted


def keyring_ships_keys(deb: Path, keys_dir: Path, workdir: Path) -> bool:
    """Does the keyring package ship exactly the key files of the dir?"""
    extracted = _extract(deb, workdir)
    return extracted is not None and same_tree(extracted / "etc/apt/trusted.gpg.d", keys_dir)


def same_keyring_keys(a: Path, b: Path, workdir: Path) -> bool:
    """Do two keyring packages ship the same keys?"""
    extracted = _extract(b, workdir)
    return extracted is not None and keyring_ships_keys(a, extracted / "etc/apt/trusted.gpg.d", workdir)


# --- build -----------------------------------------------------------------------------------------------------


def build(cfg: Config, paths: Paths, fingerprints: list[str], published: Published) -> list[Path]:
    """Build the keyring package (outside of scan-dir, it is added to the repo explicitly), returns the .deb(s)."""
    keyring_dir = paths.keyring
    keys_dir = keyring_dir / "trusted.gpg.d"
    keys_dir.mkdir(parents=True, exist_ok=True)
    keyring_time = 0
    files: list[str] = []
    for fingerprint in fingerprints:
        name = keyring_file_name(
            cfg.keyring_name, gpg.creation_date(fingerprint), fingerprint, lambda n: (keys_dir / n).exists()
        )
        keyring_time = max(keyring_time, gpg.key_epoch(fingerprint))
        (keys_dir / name).write_bytes(gpg.export([fingerprint]))
        files.append(name)

    keyrings = published_keyrings(cfg, paths)
    found = newest(keyrings)
    if found is not None:
        published_keyring, published_version = found
        taken = [v for _, v in keyrings] + [e.version for e in published.all_entries if e.package == cfg.keyring_name]
        decision = decide_version(
            keyring_time,
            published_version,
            lambda: keyring_ships_keys(published_keyring, keys_dir, paths.tmpdir),
            lambda v: version_taken(taken, v),
        )
        # downloaded via published-url: keep the published file, it ships exactly the current keys
        if decision.keep_published and published_keyring.is_relative_to(paths.published_keyring):
            paths.published.mkdir(parents=True, exist_ok=True)
            shutil.copy(published_keyring, paths.published)
        if decision.notice is not None:
            gha.notice(*decision.notice)
    else:
        decision = decide_version(keyring_time, None, lambda: False, lambda _v: False)
        if debs.find_packages(cfg.import_dir):
            # packages were imported, but not the keyring (e.g. filtered by import-from-repo-regex): a removed key
            # could be republished with the same version, which clients never upgrade to
            gha.warning(
                "Published keyring package not imported",
                f"Packages were imported, but no {cfg.keyring_name} package. If this repository was signed before, "
                "include the keyring package in import-from-repo-regex, otherwise removing a key from signing-key "
                "may not reach clients (see README, Key rotation). On the first signed run this can be ignored.",
            )

    warn_dollar_inputs(cfg)
    config = nfpm_config(cfg, decision, files)
    (keyring_dir / "keyring-nfpm.yaml").write_bytes(config.encode("utf-8", "surrogateescape"))
    proc.run(
        [cfg.nfpm, "package", "--config", "keyring-nfpm.yaml", "--packager", "deb", "--target", f"{keyring_dir}/"],
        cwd=keyring_dir,
        env=nfpm_env(),
    )
    built = [p for p in keyring_dir.iterdir() if p.name.endswith(".deb") and not p.name.startswith(".")]
    return sorted(built, key=lambda p: os.fsencode(p.name))
