"""Package selection of a run: architectures, precedence of package sources, dedup and section/priority fallbacks."""

from __future__ import annotations

import filecmp
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import debs, gha, keyring, reprepro_conf
from .config import Config, Paths
from .http import redact

if TYPE_CHECKING:
    from .published import Published
    from .reprepro import Reprepro

# colored progress lines
SKIP_KEYRING = "\x1b[0;33mSkipping keyring package {} (repository is unsigned)\x1b[0m\n"
CHECKING = "\x1b[1;36m[{} {}] Checking for package {} {} ({}) in current repo cache ...\x1b[0m "
OK = "\x1b[0;32mOK\x1b[0m\n"
ADDING = "\x1b[0;38;5;166mAdding\x1b[0m\n"


def _out(text: str) -> None:
    """No implicit newline, flushed to stay in order with subprocess output."""
    sys.stdout.write(text)
    sys.stdout.flush()


def _is_dsc(path: Path) -> bool:
    return path.suffix == ".dsc"


def package_origin(path: Path, cfg: Config, paths: Paths, published_url: str) -> str:
    """Human readable origin of a package file."""
    if cfg.import_dir is not None and path.is_relative_to(cfg.import_dir):
        return "the published copy (imported)"
    if path.is_relative_to(paths.published):
        return f"the published copy ({published_url})"
    if path.is_relative_to(paths.state):
        return "the published copy (reprepro state in scan-dir/.repo)"
    if path.is_relative_to(paths.keyring):
        return "the rebuilt keyring package"
    if path.is_relative_to(cfg.scan_dir):
        return f"{path.relative_to(cfg.scan_dir)} in scan-dir"
    return path.name


def detect_architectures(dirs: list[Path | None]) -> list[str]:
    """Architectures of the packages below the dirs: binary architectures sorted, "source" (for .dsc) last.

    "all" is no repository architecture (reprepro adds those packages to every architecture).
    """
    seen: set[str] = set()
    has_source = False
    for directory in dirs:
        for package in debs.find_packages(directory):
            if _is_dsc(package):
                has_source = True
                continue
            arch = debs.field(package, "Architecture")
            if arch and arch != "all":
                seen.add(arch)
    archs = sorted(seen)
    if has_source:
        archs.append("source")
    return archs


def _same_content(a: Path | str, b: Path | str) -> bool:
    """``cmp -s``, errors count as different."""
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def collect(cfg: Config, paths: Paths, published: Published, keyring_debs: list[Path] | None) -> list[Path]:
    """Packages in order of precedence for the same name/version/arch:

    1. imported (already published, pool files must not change under the same name)
    2. downloaded from the published repo (newest keyring, published versions of changed rebuilds)
    3. the freshly built keyring package (signed only, ``keyring_debs`` not None)
    4. scan-dir
    """
    imported = debs.find_packages(cfg.import_dir)
    scanned = debs.find_packages(cfg.scan_dir)
    # rebuilds that differ from the published package with the same name/version/arch: keep the published one
    # (the keyring package is handled by the keyring version check)
    for package in scanned:
        if package.suffix != ".deb":
            continue
        entry = published.entry(
            debs.field(package, "Package"), debs.field(package, "Version"), debs.field(package, "Architecture")
        )
        if entry is None:
            continue
        name = entry.filename.rsplit("/", 1)[-1]
        if debs.sha256(package) != entry.sha256 and not (paths.published / name).exists():
            published.download(entry, paths.published)
    packages = [*imported, *debs.find_packages(paths.published)]
    if keyring_debs is not None:
        packages += keyring_debs
    packages += scanned
    return packages


@dataclass
class Selection:
    """Packages to add, grouped by the section/priority fallbacks they need."""

    # (needs the section input, needs the priority input) -> .deb files
    debs: dict[tuple[bool, bool], list[Path]] = field(default_factory=dict)
    dscs: list[Path] = field(default_factory=list)
    changed: int = 0


def needs_fallback(field_name: str, value: str, current: str, override: str, package: str) -> bool:
    """section/priority inputs only fill fields neither the package nor the override file sets."""
    return bool(value) and not current and not reprepro_conf.override_has_field(override, package, field_name)


class Selector:
    def __init__(self, cfg: Config, paths: Paths, published: Published, repo: Reprepro, deb_override: str) -> None:
        self.cfg = cfg
        self.paths = paths
        self.published_url = redact(published.url)
        self.repo = repo
        self.deb_override = deb_override
        self.selection = Selection()

    def _origin(self, path: Path) -> str:
        return package_origin(path, self.cfg, self.paths, self.published_url)

    def changed_package(self, name: str, version: str, arch: str, kept: Path, ignored: Path) -> None:
        """A package differs from the published (or first found) one with the same name/version/arch, which is
        kept: clients would get hash sum mismatches if the pool file changed under the same name."""
        self.selection.changed += 1
        level = "error" if self.cfg.fail_on_changed_package else "warning"
        gha.annotate(
            level,
            "Package not replaced",
            f"{name} {version} ({arch}): {self._origin(ignored)} differs from {self._origin(kept)}, which is kept. "
            "Bump the version to publish a changed package.",
        )

    def keyring_kept_notice(self, package: Path) -> None:
        """The rebuilt keyring package only differs in package metadata (maintainer, homepage, section, priority,
        nfpm version) from the published one with the same version and the same keys."""
        gha.notice(
            "Keyring package kept",
            f"The rebuilt {package.name} only differs in package metadata from the published one "
            "with the same version, keeping the published one. Metadata changes are published with the next key "
            "update.",
        )

    def _compare(self, name: str, version: str, arch: str, kept: Path, package: Path) -> None:
        if _same_content(kept, package):
            return
        if name == self.cfg.keyring_name and keyring.same_keyring_keys(kept, package, self.paths.tmpdir):
            self.keyring_kept_notice(package)
        else:
            self.changed_package(name, version, arch, kept, package)

    def select(self, packages: list[Path]) -> Selection:
        cfg = self.cfg
        seen: dict[tuple[str, str, str], Path] = {}
        for package in packages:
            if _is_dsc(package):
                name = package.name.split("_", 1)[0]
                version = debs.dsc_version(package)
                arch = "source"
            else:
                name = debs.field(package, "Package")
                version = debs.field(package, "Version")
                arch = debs.field(package, "Architecture")
            if not cfg.signing_enabled and name == cfg.keyring_name:
                # e.g. mirrored via import-from-repo-url from a previously signed repo
                _out(SKIP_KEYRING.format(package.name))
                continue
            _out(CHECKING.format(cfg.codename, cfg.component, name, version, arch))
            if arch == "all":
                filter_ = f"Package (=={name}), $Version (=={version})"
            else:
                filter_ = f"Package (=={name}), $Version (=={version}), $Architecture (=={arch})"
            # skip packages already present in an existing repo db (copied from scan-dir/.repo, entries without pool
            # file are removed before)
            if self.repo.has_db:
                filename = self.repo.find_filename(filter_)
                if filename is not None:
                    _out(OK)
                    # .dsc entries have no Filename, only binary packages are compared
                    if filename:
                        self._compare(name, version, arch, self.repo.basedir / filename, package)
                    continue
            # same package found multiple times (e.g. imported and rebuilt, or in several dirs), the first one wins
            key = (name, version, arch)
            if key in seen:
                _out(OK)
                self._compare(name, version, arch, seen[key], package)
                continue
            seen[key] = package
            _out(ADDING)
            if _is_dsc(package):
                self.selection.dscs.append(package)
                continue
            group = (
                needs_fallback("Section", cfg.section, debs.field(package, "Section"), self.deb_override, name),
                needs_fallback("Priority", cfg.priority, debs.field(package, "Priority"), self.deb_override, name),
            )
            self.selection.debs.setdefault(group, []).append(package)
        return self.selection
